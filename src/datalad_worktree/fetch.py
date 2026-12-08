"""
Ship a worktree's commits back into the main checkout.

The counterpart of ``add``: you create a worktree, run the long pipeline
there, and then want the results in the main checkout with the mtimes the
pipeline produced.

Plain ``git merge``/``git rebase`` gets the *content* right and the mtimes
wrong. Git moves only what it has to rewrite, so:

- an output whose content changed has its file and its immediate parent
  directory updated -- git wrote them;
- the grandparent directory is never updated, because a directory's mtime
  tracks only its own entries and a pipeline usually writes two levels down;
- an output that came out byte-identical produces no commit at all, so
  nothing is shipped and nothing moves.

Snakemake (and Make, and redo) decide staleness by mtime, so in the second
and third cases freshly computed results look stale and re-run. This module
therefore does the transport and then copies the mtimes back out of the
worktree, reusing ``mtimes.sync_dataset`` with the direction reversed: the
worktree is the reference, the main checkout is the target. Matching on blob
OID means only byte-identical content inherits an mtime, so the update can
never claim freshness for content the main checkout does not have.

**Fast-forward when possible, a merge only when git says it is safe.** A
fast-forward is preferred because it cannot conflict. When a dataset has
diverged -- which happens routinely, since recording a subdataset's new state
in the superdataset is itself a superdataset commit -- ``git merge-tree
--write-tree`` is asked to perform the merge in memory first. It merges
cleanly when the two sides moved different paths, and reports a conflict when
both moved the same one, notably the same submodule gitlink. Only the latter
is refused, because a gitlink conflict does not resolve by re-saving the
superdataset: it leaves the superdataset pointing at a commit its own
subdataset checkout does not have. Every dataset is judged up front, so a
refusal touches nothing.

Fast-forward is also what makes shipping into a *dirty* checkout safe, which
``git rebase`` -- the obvious alternative -- cannot do. Rebase replays
commits and so demands a clean tree unconditionally, even when the modified
files have nothing to do with it. A fast-forward only moves ``HEAD`` and
rewrites the paths that differ, so it needs only *those* paths clean, and it
refuses without changing anything when they are not. When the checkout is
strictly behind, both land on the same commit anyway. The pre-flight
therefore checks for that overlap rather than for a clean tree, which lets
work continue in the main checkout -- development in a ``code/``
subdataset, say -- while results are shipped in from a worktree.

See https://github.com/just-meng/datalad-worktree/issues/21
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from datalad_worktree.core import (
    WorktreeReport,
    WorktreeResult,
    commits_ahead,
    git,
    git_branch_checked_out_at,
    git_current_branch,
    git_worktree_prune,
    is_git_repo_root,
    validate_superds,
)
from datalad_worktree.discovery import discover_subdatasets
from datalad_worktree.mtimes import dirty_paths, sync_dataset

logger = logging.getLogger(__name__)

# Marked like datalad's own "[DATALAD RUNCMD]" so the log makes plain that
# the extension made this merge, not the user.
MERGE_COMMIT_PREFIX = "[DATALAD WORKTREE]"


def main_working_tree(worktree_path: Path) -> Path | None:
    """
    The working tree a *superdataset* worktree was created from.

    Only sound for the superdataset. For a subdataset whose ``.git`` is a
    gitlink into ``<super>/.git/modules/<name>``, git reports that git
    directory as the repository's main worktree -- it is not a working tree
    at all, and its parent is not the subdataset. Subdatasets are therefore
    mapped by relative path against the resolved superdataset instead.
    """
    result = git(worktree_path, "rev-parse", "--git-common-dir")
    if result.returncode != 0:
        return None

    common = Path(result.stdout.strip())
    if not common.is_absolute():
        common = (worktree_path / common).resolve()
    if common.name != ".git":
        return None

    candidate = common.parent
    return candidate if is_git_repo_root(candidate) else None


def resolve_fetch_source(target: str | None, dataset: Path) -> Path:
    """
    Resolve what to fetch from.

    Read the way ``delete`` reads its target: an existing path is taken as
    one, anything else is looked up as a branch. The branch lookup runs
    against ``dataset`` and works from inside another worktree too, since
    ``git worktree list`` reports every worktree of the repository.

    Omitting it means "the working tree this one was created from", which is
    only answerable from inside a linked worktree -- the common case of
    standing in a worktree and wanting its mtimes refreshed.

    Raises
    ------
    ValueError
        If no worktree can be found for ``target``, or no target is given and
        this is not a linked worktree.
    """
    if target is None:
        source = main_working_tree(dataset)
        # For a main checkout that resolves to the checkout itself, which is no
        # use as a source -- only a linked worktree knows where it came from.
        if source is None or source == Path(dataset).resolve():
            raise ValueError(
                f"{dataset} is not a linked worktree, so there is no default "
                f"source; name a worktree path or branch to fetch from"
            )
        return source

    if Path(target).exists():
        return Path(target).resolve()

    dataset_root = validate_superds(dataset)
    # A directory removed with `rm -rf` lingers in git's administrative
    # data; drop it before trusting the lookup.
    git_worktree_prune(dataset_root)
    worktree_root = git_branch_checked_out_at(dataset_root, target)
    if worktree_root is None:
        raise ValueError(
            f"no worktree on branch '{target}' in {dataset_root}, and no such path"
        )
    return worktree_root.resolve()


@dataclass
class DatasetPair:
    """One dataset, as it exists on both sides of a fetch."""
    dataset_path: str  # "." for the superdataset, else the relative path
    main: Path         # the checkout being fetched into
    worktree: Path     # the worktree being shipped from


def dataset_pairs(main_root: Path, worktree_root: Path) -> list[DatasetPair]:
    """
    Every dataset to fetch, superdataset first then subdatasets by path.

    Subdatasets are discovered from the *worktree*, since that is the side
    that knows what the pipeline actually worked on. A subdataset missing or
    uninitialised on either side is dropped: there is nothing to ship.
    """
    pairs = [DatasetPair(".", main_root, worktree_root)]
    for subds in discover_subdatasets(worktree_root):
        main = main_root / subds.rel_path
        worktree = worktree_root / subds.rel_path
        if subds.installed and is_git_repo_root(worktree) and is_git_repo_root(main):
            pairs.append(DatasetPair(subds.rel_path, main, worktree))
    return pairs


def incoming_paths(main: Path, branch: str) -> set[str]:
    """
    Tracked paths that bringing ``branch`` into ``main`` would rewrite.

    Compared against the merge base rather than ``HEAD``, so that for a
    diverged pair it lists what the *branch* changed and not what this side
    changed. For a fast-forward the merge base is ``HEAD`` and the two are
    the same thing.
    """
    base = git(main, "merge-base", "HEAD", branch).stdout.strip() or "HEAD"
    result = git(main, "diff", "--name-only", "-z", f"{base}..{branch}")
    if result.returncode != 0:
        return set()
    return {path for path in result.stdout.split("\0") if path}


def fast_forward_state(main: Path, worktree: Path) -> tuple[str, str]:
    """
    How ``main`` stands relative to what ``worktree`` has checked out.

    Returns ``(state, branch)``:

    ``ready``
        The worktree is strictly ahead; a fast-forward will bring it in.
    ``up-to-date``
        Both sides are on the same commit.
    ``behind``
        The worktree's tip is already contained in ``main`` -- typically
        because work continued in the main checkout while the worktree sat
        still. There is nothing to ship, which is not an error.
    ``diverged``
        Both sides have commits the other lacks. Needs a real merge, which
        ``merge_prediction`` decides the safety of.
    ``no-branch``
        The worktree is on a detached HEAD; there is no branch to bring in.
    """
    branch = git_current_branch(worktree)
    if not branch:
        return "no-branch", ""

    tip = git(worktree, "rev-parse", "HEAD")
    head = git(main, "rev-parse", "HEAD")
    if tip.returncode != 0 or head.returncode != 0:
        return "no-branch", branch
    tip_oid, head_oid = tip.stdout.strip(), head.stdout.strip()

    if tip_oid == head_oid:
        return "up-to-date", branch

    # Fast-forwardable exactly when the main tip is an ancestor of the
    # worktree tip: the worktree is strictly ahead.
    if git(main, "merge-base", "--is-ancestor", head_oid, tip_oid).returncode == 0:
        return "ready", branch

    # The mirror case: the worktree is strictly behind, so it has nothing
    # this checkout lacks. Common with a `code/` subdataset that is consumed
    # in the worktree while development continues in the main checkout.
    if git(main, "merge-base", "--is-ancestor", tip_oid, head_oid).returncode == 0:
        return "behind", branch

    return "diverged", branch


def _merge_by_fast_forward(main: Path, branch: str) -> subprocess.CompletedProcess:
    """
    Merge ``branch`` into ``main``'s HEAD by building the merge commit in
    memory and fast-forwarding to it.

    ``git merge`` saves local changes with ``git stash create`` before any
    real merge, and dies with "stash failed" when that child fails -- which
    it does silently when its own index refresh settles a file the merge's
    refresh didn't. Our mtime copy leaves exactly such stat-dirty files in
    the main checkout, and under parallel jobs the merge failed this way in
    2 of about 90 test runs. A fast-forward never stashes, and it refuses
    local changes in the paths it rewrites just as the merge did.
    ``merge-tree`` is the same "ort" merge, which the pre-flight has already
    called clean.
    """
    tree = git(main, "merge-tree", "--write-tree", "HEAD", branch)
    if tree.returncode != 0:
        return tree
    commit = git(main, "commit-tree", tree.stdout.split()[0], "-p", "HEAD", "-p", branch,
                 "-m", f"{MERGE_COMMIT_PREFIX} Merge worktree branch '{branch}'")
    if commit.returncode != 0:
        return commit
    return git(main, "merge", "--ff-only", commit.stdout.strip())


def merge_prediction(main: Path, branch: str) -> tuple[str, set[str]]:
    """
    Whether merging ``branch`` into ``main`` would conflict, without merging.

    ``git merge-tree --write-tree`` performs the merge entirely in memory and
    exits 1 listing the conflicted paths, so divergence can be judged before
    the working tree is touched. That distinction matters: two superdataset
    commits that move *different* paths -- results on one side, a ``code``
    gitlink on the other -- merge cleanly, while both sides moving the *same*
    gitlink is the case that leaves a superdataset pointing at a commit its
    own subdataset checkout does not have.

    Returns ``("clean", set())``, ``("conflict", paths)``, or
    ``("unsupported", set())`` when git is too old to be asked (before 2.38).
    """
    result = git(main, "merge-tree", "--write-tree", "--name-only", "HEAD", branch)
    if result.returncode == 0:
        return "clean", set()
    if result.returncode != 1:
        logger.debug("merge-tree unavailable in %s: %s", main, result.stderr.strip())
        return "unsupported", set()

    # "<tree oid>\n<conflicted path>...\n\n<informational messages>"
    conflicted: set[str] = set()
    for line in result.stdout.splitlines()[1:]:
        if not line.strip():
            break
        conflicted.add(line.strip())
    return "conflict", conflicted


def collisions(main: Path, branch: str) -> set[str]:
    """
    Paths the fetch would rewrite that also have uncommitted changes.

    A dirty working tree is *not* by itself a reason to refuse. ``git merge
    --ff-only`` updates a dirty checkout happily as long as the incoming
    commits do not touch the modified paths, and it refuses without changing
    anything when they do. Only that overlap is a real obstacle, and only it
    is reported -- which is what lets the main checkout carry unrelated
    work-in-progress (say, development in a ``code/`` subdataset) while
    results are shipped in from a worktree.

    An unstaged deletion is not an obstacle either, because git overwrites it
    in both a fast-forward and a merge. The deleted content is still in
    ``HEAD``, so nothing is lost. Git refuses a staged deletion, a
    modification (staged or not) and a typechange such as ``git annex
    unlock``. Those stay collisions. Snakemake depends on the exception: it
    deletes a stale output in the main checkout before running the job, so
    each rerun shipped from a worktree arrives at an unstaged deletion of
    exactly the paths it brings. ``dirty_paths()`` must keep counting
    deletions, because the mtime rules use it, so the exception lives here.
    """
    return incoming_paths(main, branch) & (dirty_paths(main) - unstaged_deletions(main))


def unstaged_deletions(main: Path) -> set[str]:
    """
    Tracked paths deleted from the working tree while the index still
    matches ``HEAD``: ``git status`` code `` D``.

    A path that is also staged differently (``MD``) is left out, since its
    index entry holds content that ``HEAD`` doesn't have.
    """
    deleted = git(
        main, "diff", "--name-only", "-z", "--diff-filter=D",
        "--ignore-submodules=all",
    )
    staged = git(
        main, "diff", "--cached", "--name-only", "-z", "--ignore-submodules=all",
    )
    if deleted.returncode != 0 or staged.returncode != 0:
        return set()
    return (
        {p for p in deleted.stdout.split("\0") if p}
        - {p for p in staged.stdout.split("\0") if p}
    )


def preflight(pairs: list[DatasetPair]) -> list[tuple[str, str]]:
    """
    Check every dataset before touching any of them.

    Returns ``(dataset_path, error_message)`` pairs; empty means all clear.
    """
    errors: list[tuple[str, str]] = []
    for pair in pairs:
        state, branch = fast_forward_state(pair.main, pair.worktree)

        if state == "no-branch":
            errors.append((
                pair.dataset_path,
                f"{pair.worktree} has a detached HEAD, no branch to bring in",
            ))
            continue

        if state in ("up-to-date", "behind"):
            continue  # nothing to bring in, so nothing can collide

        if state == "diverged":
            verdict, conflicted = merge_prediction(pair.main, branch)
            if verdict == "conflict":
                errors.append((
                    pair.dataset_path,
                    f"'{branch}' conflicts with "
                    f"{git_current_branch(pair.main) or 'HEAD'} in: "
                    f"{_listed(conflicted)}; resolve it yourself, then re-run "
                    f"to refresh mtimes",
                ))
                continue
            if verdict == "unsupported":
                errors.append((
                    pair.dataset_path,
                    f"'{branch}' has diverged and this git cannot predict the "
                    f"merge (needs 2.38+); merge it yourself, then re-run to "
                    f"refresh mtimes",
                ))
                continue

        clash = collisions(pair.main, branch)
        if clash:
            errors.append((
                pair.dataset_path,
                f"fetching would overwrite uncommitted changes in: "
                f"{_listed(clash)}; commit, stash or discard them first",
            ))
    return errors


def _listed(paths: set[str], limit: int = 5) -> str:
    """Render a path set for an error message, without dumping hundreds."""
    shown = ", ".join(sorted(paths)[:limit])
    extra = len(paths) - limit
    return f"{shown} (+{extra} more)" if extra > 0 else shown


def fetch_nested_worktrees(
    main_path: Path,
    worktree_path: Path,
    dry_run: bool = False,
    preserve_mtimes: bool = True,
    changed_since: int | None = None,
) -> Iterator[WorktreeReport]:
    """
    Fast-forward a worktree's commits into the main checkout, mtimes included.

    Datasets are merged deepest-first so that when a superdataset's gitlink
    arrives, the subdataset commit it names is already present locally.
    The mtime refresh runs afterwards, across the whole hierarchy.

    Parameters
    ----------
    main_path : Path
        Root of the checkout to fetch into.
    worktree_path : Path
        Root of the worktree to ship from.
    dry_run : bool
        Report what would happen, change nothing.
    preserve_mtimes : bool
        Copy mtimes from the worktree afterwards. Without this the update is
        content-correct but leaves results looking stale.
    changed_since : int, optional
        Copy only the mtimes of files modified after this time (ns) in
        the worktree, as ``exec`` does for one checked out without mtimes.

    Yields
    ------
    WorktreeReport
        One or more per dataset.

    Raises
    ------
    ValueError
        If either side is not a dataset root, or they are the same tree.
    """
    main_root = validate_superds(main_path)
    worktree_root = validate_superds(worktree_path)
    if main_root == worktree_root:
        raise ValueError(f"{worktree_root} is its own target; nothing to fetch")

    pairs = dataset_pairs(main_root, worktree_root)

    def report(pair: DatasetPair, result: WorktreeResult, branch: str,
               message: str = "") -> WorktreeReport:
        return WorktreeReport(
            dataset_path=pair.dataset_path,
            source=pair.worktree,
            destination=pair.main,
            result=result,
            branch=branch,
            message=message,
        )

    # ── Pre-flight: all-or-nothing, before anything is touched ───────────
    errors = preflight(pairs)
    if errors:
        by_path = {pair.dataset_path: pair for pair in pairs}
        for dataset_path, message in errors:
            yield report(by_path[dataset_path], WorktreeResult.FAILED, "", message)
        return

    # ── Transport, deepest-first so gitlink targets exist locally ────────
    for pair in reversed(pairs):
        state, branch = fast_forward_state(pair.main, pair.worktree)
        if state in ("up-to-date", "behind"):
            # "behind" is the normal state of a dataset the worktree only
            # consumed -- a `code/` subdataset developed further in the main
            # checkout while the run was going on. Nothing to bring in.
            message = ("already up to date" if state == "up-to-date"
                       else "this checkout is ahead")
            yield report(pair, WorktreeResult.SKIPPED_UP_TO_DATE, branch, message)
            continue

        ahead = commits_ahead(pair.main, branch) or 0
        how = "fast-forward" if state == "ready" else "merge"
        if dry_run:
            yield report(pair, WorktreeResult.SKIPPED_DRY_RUN, branch,
                         f"would {how} {ahead} commits from '{branch}'")
            continue

        if state == "ready":
            merged = git(pair.main, "merge", "--ff-only", branch)
        else:
            # Divergence that merge-tree called clean. Pre-flight already
            # refused anything it predicted would conflict.
            merged = _merge_by_fast_forward(pair.main, branch)

        if merged.returncode != 0:
            # Pre-flight cleared this, so the state changed underneath us.
            # Undo any half-applied merge and stop rather than leave the
            # hierarchy part-shipped.
            git(pair.main, "merge", "--abort")
            detail = (merged.stderr or merged.stdout).strip().replace("\n", " ")
            yield report(pair, WorktreeResult.FAILED, branch,
                         f"{how} failed: {detail[:160]}")
            return

        yield report(pair, WorktreeResult.FETCHED, branch,
                     f"{how} {ahead} commits from '{branch}'")

    # ── Refresh mtimes from the worktree ────────────────────────────────
    # Reversed direction: the worktree is the reference, the main checkout is
    # the target. This is what makes byte-identical results stop looking
    # stale, since the transport moved nothing for them.
    if preserve_mtimes and not dry_run:
        for pair in pairs:
            yield from sync_dataset(
                dataset_path=pair.dataset_path,
                source=pair.worktree,
                worktree_path=pair.main,
                branch=git_current_branch(pair.main),
                changed_since=changed_since,
            )
