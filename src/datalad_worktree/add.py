"""
Add command: create nested git worktrees.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from collections.abc import Generator, Iterator
from pathlib import Path

from datalad_worktree.container import configure_dataset
from datalad_worktree.core import (
    WorktreeReport,
    WorktreeResult,
    commits_ahead,
    git,
    git_branch_checked_out_at,
    git_branch_exists,
    git_current_branch,
    git_worktree_list,
    is_git_repo,
    toplevel,
    validate_superds,
)
from datalad_worktree.discovery import (
    SubDataset,
    commit_present,
    discover_subdatasets,
    recorded_hierarchy,
)
from datalad_worktree.fetch import fast_forward_state
from datalad_worktree.mtimes import sync_dataset

logger = logging.getLogger(__name__)


def _git_worktree_add(
    repo_path: Path,
    dest_path: Path,
    branch: str,
    force: bool = False,
    start_point: str | None = None,
) -> tuple[WorktreeResult, str]:
    """Run `git worktree add` for a single repository."""
    cmd = ["git", "-C", str(repo_path), "worktree", "add"]

    if force:
        cmd.append("--force")

    # -B creates the branch, or moves an existing one, so every worktree
    # starts from the checkout's HEAD -- or from the commit --follow-parent
    # names -- rather than from wherever an earlier run left the branch.
    cmd.extend(["-B", branch, str(dest_path)])
    if start_point is not None:
        cmd.append(start_point)

    logger.debug("Running: %s", " ".join(cmd))

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return (WorktreeResult.FAILED, "git worktree add timed out after 120s")
    except FileNotFoundError:
        return (WorktreeResult.FAILED, "git executable not found")

    if result.returncode != 0:
        stderr = result.stderr.strip()
        return (WorktreeResult.FAILED, f"git worktree add failed: {stderr}")

    return (WorktreeResult.CREATED, "")


def _repair_annex_layout(
    dataset_path: str,
    source: Path,
    worktree: Path,
    branch: str,
) -> Iterator[WorktreeReport]:
    """
    Make a new worktree's annexed files reachable if git-annex's hook did not.

    In a linked worktree ``.git`` is a gitfile -- ``gitdir: <path>``, which
    only git follows. git-annex's locked files are relative symlinks into
    ``.git/annex/objects``, which the kernel resolves, and it cannot resolve
    a path through a file. git-annex repairs this whenever one of its
    commands starts in the worktree: ``.git`` becomes a symlink to the gitdir,
    which gets an ``annex -> <common dir>/annex`` link. ``git worktree add``
    normally starts one twice over, both installed by ``git annex init``:
    ``git-annex filter-process`` for every regular file the ``* filter=annex``
    attribute covers, and the ``post-checkout`` hook, ``git annex smudge
    --update``. Without both, every annexed file in the worktree is a broken
    link, and every unlocked one is still its pointer text. Snakemake reads
    both as missing outputs.

    Found on a dataset that had kept its ``[filter "annex"]`` config but lost
    ``.git/hooks/`` and the ``* filter=annex`` line of ``.git/info/attributes``.
    Its worktree asked to regenerate 68 up-to-date outputs. In every
    worktree of a healthy dataset ``.git`` had become a symlink within a
    second of creation. In a scratch repository with a regular file,
    removing the hooks alone left worktrees working, and removing the
    attribute as well broke them.

    The check is on the outcome, whether ``.git/annex`` resolves, not on
    the hook file or the attribute. Hooks can also live under
    ``core.hooksPath``, or fail, and the filter only runs if a regular file
    is checked out. The
    repair runs the hook's own command, so the worktree ends up as the hook
    would have left it, unlocked content included. It is reported rather
    than done silently, because the cause sits in the source dataset and
    only ``git annex init`` there fixes it. That restores the hooks and the
    attribute, whose absence also affects the main checkout.

    Skipped for datasets without git-annex, and where ``core.symlinks`` is
    false: git-annex leaves ``.git`` a file there, and annexed files are
    unlocked rather than symlinks.
    """
    if git(worktree, "config", "--get", "annex.version").returncode != 0:
        return
    if git(worktree, "config", "--type=bool", "core.symlinks").stdout.strip() == "false":
        return
    if (worktree / ".git" / "annex").is_dir():
        return

    def report(result: WorktreeResult, message: str) -> WorktreeReport:
        return WorktreeReport(
            dataset_path=dataset_path,
            source=source,
            destination=worktree,
            result=result,
            branch=branch,
            message=message,
        )

    repair = git(worktree, "annex", "smudge", "--update")
    if repair.returncode != 0 or not (worktree / ".git" / "annex").is_dir():
        detail = repair.stderr.strip() or ".git/annex still does not resolve"
        yield report(
            WorktreeResult.FAILED,
            f"annexed files are unreachable (git-annex did not run during "
            f"checkout, and running its post-checkout hook here failed: "
            f"{detail}); try `git annex init` in {source}",
        )
        return

    yield report(
        WorktreeResult.ANNEX_REPAIRED,
        f"git-annex did not run during checkout, so ran `git annex smudge "
        f"--update`; run `git annex init` in {source} to restore its hooks "
        f"and attributes",
    )


def _prepare_destination(dest_path: Path) -> None:
    """
    Prepare the destination path for a worktree.

    When the parent worktree is created, git may place a gitlink file or an
    empty directory at the subdataset mount point. We need to remove that
    so `git worktree add` can create its own directory.
    """
    if not dest_path.exists():
        dest_path.parent.mkdir(parents=True, exist_ok=True)
    elif dest_path.is_file():
        logger.debug("Removing placeholder file at %s", dest_path)
        dest_path.unlink()
    elif dest_path.is_dir():
        entries = list(dest_path.iterdir())
        if entries and [e.name for e in entries] != [".git"]:
            logger.warning(
                "Destination %s exists and is non-empty; git worktree add may fail",
                dest_path,
            )
            return
        logger.debug("Removing placeholder directory at %s", dest_path)
        for entry in entries:
            entry.unlink() if entry.is_file() else shutil.rmtree(entry)
        dest_path.rmdir()


def existing_worktrees(
    worktree_root: Path, datasets: list[SubDataset],
) -> list[tuple[str, Path, Path]]:
    """
    ``(dataset_path, repo, worktree)`` for destinations git already knows.

    Only paths git reports as worktrees are listed. A stray directory that
    merely happens to sit at the destination is deliberately not included:
    ``--force`` replaces worktrees, it does not delete arbitrary directories.
    """
    found: list[tuple[str, Path, Path]] = []
    for ds in datasets:
        destination = worktree_root / ds.rel_path
        known = {entry.path.resolve() for entry in git_worktree_list(ds.abs_path)}
        if destination.exists() and destination.resolve() in known:
            found.append((ds.rel_path, ds.abs_path, destination))
    return found


def unmerged_branches(datasets: list[SubDataset], branch: str) -> list[tuple[str, str]]:
    """
    Which existing branches, about to be reset, still hold commits their checkout lacks.

    That is a finished run whose results were never fetched, so resetting the
    branch would orphan them. Refused unless ``--force``, and so is a branch
    git cannot count: a reset moves the branch pointer, so refusing on an
    unanswered question is the safe direction.
    """
    blocked: list[tuple[str, str]] = []
    for ds in datasets:
        if not git_branch_exists(ds.abs_path, branch):
            continue
        ahead = commits_ahead(ds.abs_path, branch)
        if ahead == 0:
            continue
        detail = (
            f"holds {ahead} commit(s) this checkout lacks" if ahead
            else "may hold commits this checkout lacks (git could not say)"
        )
        blocked.append((
            ds.rel_path,
            f"branch '{branch}' {detail}; fetch them first, resume them "
            f"under a new name with --follow-parent {branch}, "
            f"or use --force to reset it anyway",
        ))
    return blocked


def unmerged_worktrees(
    existing: list[tuple[str, Path, Path]],
) -> list[tuple[str, str]]:
    """
    Which existing worktrees still hold commits the main checkout lacks.

    Replacing one of those throws work away, so the default replacement
    refuses and ``--force`` is required. Merged means the worktree's tip is
    contained in its main checkout's HEAD -- ``up-to-date`` or ``behind`` --
    which is the state a ``worktree fetch`` leaves behind. A detached HEAD
    counts as unmerged, since there is no branch to reason about.
    """
    unmerged: list[tuple[str, str]] = []
    for dataset_path, repo, worktree in existing:
        state, branch = fast_forward_state(repo, worktree)
        if state in ("up-to-date", "behind"):
            continue
        detail = (
            "detached HEAD" if state == "no-branch"
            else f"'{branch}' has commits not in {git_current_branch(repo) or 'HEAD'}"
        )
        unmerged.append((
            dataset_path,
            f"{worktree} still holds unmerged work ({detail}); "
            f"fetch it first, or use --force to discard it",
        ))
    return unmerged


def _delete_worktree_at(
    superds_path: Path, worktree_root: Path,
) -> Generator[WorktreeReport, None, bool]:
    """
    Delete every worktree at ``worktree_root``, branches included.

    Used to replace an old worktree and to roll back a failed creation, both
    only after the pre-flight has cleared it, hence ``force``. Returns whether
    every deletion succeeded.
    """
    from datalad_worktree.delete import delete_nested_worktrees

    ok = True
    for report in delete_nested_worktrees(
        superds_path=superds_path,
        target=str(worktree_root),
        delete_branch=True,
        force=True,
    ):
        ok = ok and report.result != WorktreeResult.FAILED
        yield report
    return ok


def _preflight_check(
    worktree_root: Path, branch: str, datasets: list[SubDataset], replacing: bool,
) -> list[tuple[str, str]]:
    """
    Check all datasets before creating any worktrees.

    ``replacing`` says the worktree at ``worktree_root`` is being replaced, so
    that its own path and its own branch checkouts are not reported as
    conflicts.

    Returns a list of (dataset_path, error_message) pairs. Empty means all clear.
    """
    errors: list[tuple[str, str]] = []
    for ds in datasets:
        if ds.rel_path == "." and worktree_root.exists() and not replacing:
            errors.append((".", f"worktree root already exists: {worktree_root}"))
            continue
        at = git_branch_checked_out_at(ds.abs_path, branch)
        if at is None:
            continue
        if replacing and at.resolve() == (worktree_root / ds.rel_path).resolve():
            continue
        errors.append((ds.rel_path, _checked_out_message(branch, at)))
    return errors


def _checked_out_message(branch: str, at: Path) -> str:
    """
    Why ``branch`` can't be used: it is checked out at ``at``.

    When ``at`` is part of a larger worktree -- a subdataset checkout inside
    a worktree of one of its superdatasets -- the message names that worktree
    and its superdataset. The bare path left it unclear why ``-f`` didn't
    replace it (#52): replacing it would cut a dataset out of that worktree.
    The outermost enclosing worktree is named, since it is the one the user
    made. A linked worktree's git dir differs from its common dir; that is
    what tells it from a subdataset checkout, whose .git is a file as well.
    """
    outermost = None
    path = at
    while path.parent != path and (top := toplevel(path.parent)) is not None:
        dirs = git(top, "rev-parse", "--path-format=absolute",
                   "--git-dir", "--git-common-dir").stdout.split()
        if len(dirs) == 2 and dirs[0] != dirs[1]:
            outermost = top
        path = top
    if outermost is None:
        return f"branch '{branch}' is already checked out at {at}"
    superdataset = git_worktree_list(outermost)[0].path
    return (f"branch '{branch}' is checked out in {outermost}, "
            f"a worktree of the superdataset {superdataset}")


def create_nested_worktrees(
    superds_path: Path,
    worktree_path: Path,
    branch: str,
    discard_unmerged: bool = False,
    follow_parent: bool = False,
    at_commit: str | None = None,
    dry_run: bool = False,
    configure_containers: bool = True,
    preserve_mtimes: bool = True,
) -> Iterator[WorktreeReport]:
    """
    Create nested git worktrees for a DataLad superdataset and all its subdatasets.

    Runs a pre-flight check before creating anything. If any non-skipped
    dataset would fail (e.g. branch already checked out elsewhere), no
    worktrees are created and errors are yielded as FAILED reports. A git
    failure the pre-flight could not foresee stops the run, and the worktrees
    created so far are deleted again.

    A worktree that already exists at the destination is replaced (issue
    #28), its branch deleted too so the recreate starts from the main
    checkout's state -- worktrees are meant to be disposable, and keeping
    one that is merged or behind buys nothing but stale mtimes. It
    refuses, changing nothing, if the worktree still holds commits the main
    checkout lacks; ``discard_unmerged`` (the CLI's ``-f``) discards those as
    well. Uncommitted changes are always discarded, as ``worktree delete
    --force`` does. Only paths git reports as worktrees are replaced, so a
    stray directory at the destination is still an error.

    ``follow_parent`` (issue #29) takes each subdataset's state from the commit
    its parent records instead of looking for ``branch`` in it, so the worktrees
    reproduce one consistent state of the hierarchy rather than one branch name
    per dataset. ``at_commit`` additionally puts the superdataset on that
    commit -- a `datalad run` record, say -- and then the whole hierarchy
    mirrors the project as it was then. With ``at_commit`` the *set* of
    datasets comes from that commit too: one added since is absent, and one
    recorded then is included even if the checkout has moved on.

    Unless ``configure_containers`` is False, every created worktree that
    registers a container gets bind-mount configuration so that
    ``datalad containers-run`` can reach the git-annex object store, which
    lives in the main repository outside the worktree.

    Unless ``preserve_mtimes`` is False, every created worktree then has the
    mtimes of its unchanged files copied over from the working tree it was
    made from. This runs last, and across all datasets at once, because the
    ordering it repairs is the *cross-dataset* one: checking the
    superdataset out before its subdatasets leaves every file in a ``code/``
    subdataset newer than every output derived from it.

    Yields
    ------
    WorktreeReport
        One report per dataset (superdataset + each subdataset).

    Raises
    ------
    ValueError
        If ``superds_path`` is not a valid git repository root.
    """
    superds_path = validate_superds(superds_path)
    worktree_root = worktree_path.resolve()

    def report(dataset_path: str, result: WorktreeResult, message: str = "") -> WorktreeReport:
        return WorktreeReport(
            dataset_path=dataset_path,
            source=superds_path / dataset_path,
            destination=worktree_root / dataset_path,
            result=result,
            branch=branch,
            message=message,
        )

    # ── Discover subdatasets ─────────────────────────────────────────────
    # Without --follow-parent the hierarchy is the one in the checkout. With
    # it, each subdataset's state -- and with a commit, the very set of them --
    # comes from what the parent dataset records. See recorded_hierarchy().
    start_points: dict[str, str] = {}
    # Why a subdataset is skipped, where "not installed" is not the whole story
    unavailable: dict[str, str] = {}
    if follow_parent:
        recorded = recorded_hierarchy(superds_path, at_commit or "HEAD")
        subdatasets = [
            SubDataset(rel_path=r.rel_path, abs_path=r.abs_path, installed=r.available)
            for r in recorded
        ]
        for r in recorded:
            if r.available:
                start_points[r.rel_path] = r.commit
            else:
                unavailable[r.rel_path] = (
                    f"recorded at {r.commit[:8]} by '{r.parent}' but not installed here"
                )
        if at_commit is not None:
            start_points["."] = at_commit
    else:
        subdatasets = discover_subdatasets(superds_path)

    # The superdataset first, then every subdataset; the ones a worktree can
    # be made of are what every check below looks at.
    datasets = [SubDataset(rel_path=".", abs_path=superds_path), *subdatasets]
    usable = [ds for ds in datasets if ds.installed and is_git_repo(ds.abs_path)]

    # ── Checks: all-or-nothing, before anything is touched ──────────────
    # An existing worktree is only looked up here, and deleted once every
    # check has passed, so that a refusal leaves it in place.
    existing = existing_worktrees(worktree_root, usable)
    refusals = [] if discard_unmerged else unmerged_worktrees(existing)

    # --follow-parent: the commit must resolve, and each recorded commit must
    # be an object the subdataset actually has -- the realistic failure is
    # that it was never fetched there, and half a hierarchy is worse than none.
    if (not refusals and follow_parent and at_commit is not None
            and not commit_present(superds_path, at_commit)):
        refusals = [(".", f"cannot resolve commit '{at_commit}' in this dataset")]
    if not refusals:
        refusals = [
            (rel, f"recorded commit {commit[:8]} is not present in this subdataset; "
                  f"fetch it first")
            for rel, commit in start_points.items()
            if rel != "." and not commit_present(superds_path / rel, commit)
        ]

    # Every existing branch is moved: to this checkout's HEAD, or under
    # --follow-parent to the recorded commit. One holding commits the
    # checkout lacks is refused first.
    if not refusals and not discard_unmerged:
        refusals = unmerged_branches(usable, branch)

    # Also under --dry-run, which would otherwise promise what the real run
    # refuses.
    if not refusals:
        refusals = _preflight_check(worktree_root, branch, usable, bool(existing))

    if refusals:
        for dataset_path, message in refusals:
            yield report(dataset_path, WorktreeResult.FAILED, message)
        return

    # ── Replace the existing worktree ────────────────────────────────────
    # The first change made: everything that can refuse has run by now.
    if existing and dry_run:
        for dataset_path, _repo, destination in reversed(existing):
            yield report(dataset_path, WorktreeResult.SKIPPED_DRY_RUN,
                         f"would replace the worktree at {destination}")
    elif existing:
        deleted_ok = yield from _delete_worktree_at(superds_path, worktree_root)
        if not deleted_ok:
            return

    # ── Create the worktrees ─────────────────────────────────────────────
    # (dataset_path, source working tree, worktree) for every one created
    created: list[tuple[str, Path, Path]] = []
    for ds in datasets:
        dest = worktree_root / ds.rel_path
        if not ds.installed:
            yield report(ds.rel_path, WorktreeResult.SKIPPED_NOT_INSTALLED,
                         unavailable.get(ds.rel_path, "not installed"))
            continue
        if ds not in usable:
            yield report(ds.rel_path, WorktreeResult.SKIPPED_NOT_GIT_REPO, "not a git repo")
            continue
        if dry_run:
            yield report(ds.rel_path, WorktreeResult.SKIPPED_DRY_RUN, "would create")
            continue

        yield report(ds.rel_path, WorktreeResult.STARTING, "creating")
        _prepare_destination(dest)
        result, message = _git_worktree_add(
            repo_path=ds.abs_path,
            dest_path=dest,
            branch=branch,
            force=discard_unmerged,
            start_point=start_points.get(ds.rel_path),
        )
        yield report(ds.rel_path, result, message)
        if result == WorktreeResult.FAILED:
            # The checks passed, so git failed for a reason they could not
            # foresee. Undo this run rather than leave half a hierarchy.
            if created:
                yield from _delete_worktree_at(superds_path, worktree_root)
            return

        created.append((ds.rel_path, ds.abs_path, dest))
        yield from _repair_annex_layout(ds.rel_path, ds.abs_path, dest, branch)

    # ── Configure container bind mounts ──────────────────────────────────
    # Only the superdataset. A container registered in a *subdataset* is not
    # configured, for two reasons: the value being written is the
    # superdataset's own path, which is a superdataset-level concern; and
    # writing it into a subdataset commits `.datalad/config` on that
    # subdataset's branch, moving it past the commit the superdataset just
    # recorded, so the new worktree would start out with a dirty gitlink.
    # Consequence: invoking a subdataset-registered container from the
    # superdataset needs its bind paths set up by hand. See issue #27.
    if configure_containers and created:
        yield from configure_dataset(
            dataset_path=".",
            worktree_path=worktree_root,
            main_superds=superds_path,
            branch=branch,
        )

    # ── Copy mtimes from the source working trees ────────────────────────
    # Last, so that anything the steps above wrote (the container step
    # commits .datalad/config) is already in place.
    if preserve_mtimes:
        for dataset_path, source, dest in created:
            yield from sync_dataset(
                dataset_path=dataset_path,
                source=source,
                worktree_path=dest,
                branch=branch,
            )
