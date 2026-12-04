"""
Delete command: delete nested worktrees by path or branch name.
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from datalad_worktree.add import unmerged_worktrees
from datalad_worktree.core import (
    GitWorktreeEntry,
    WorktreeReport,
    WorktreeResult,
    branch_refusal,
    enclosing_worktree,
    git,
    git_worktree_list,
    git_worktree_prune,
    path_refusal,
    validate_superds,
)
from datalad_worktree.discovery import dataset_repos

logger = logging.getLogger(__name__)


def _find_worktree_by_path(repo_path: Path, worktree_path: Path) -> GitWorktreeEntry | None:
    """Find a worktree entry matching the given path."""
    wt_resolved = worktree_path.resolve()
    for entry in git_worktree_list(repo_path):
        if entry.path.resolve() == wt_resolved:
            return entry
    return None


def _worktree_kind(path: Path) -> str:
    """
    Classify ``path`` as git sees it: ``"main"``, ``"linked"`` or ``"unknown"``.

    A linked worktree's git directory is ``<common-dir>/worktrees/<name>``,
    while a main working tree's git directory *is* the common directory. So
    comparing the two answers the question for any repository at any nesting
    depth, without assuming anything about the layout on disk.

    ``"unknown"`` means git found no repository at ``path`` -- it is missing,
    or a plain directory outside any repo.

    Two heuristics are deliberately not used. Comparing ``path`` against the
    repository the command was resolved against only works when that
    repository *is* the main checkout -- run from inside a worktree it makes
    the real main checkout look linked, which deleted it. And testing whether
    ``.git`` is a directory tests the layout rather than git's semantics, and
    is wrong in both directions: a subdataset added with plain ``git submodule
    add`` has a gitlink *file* there, exactly like a linked worktree (as does
    any repo made with ``--separate-git-dir``), while inside a worktree of an
    annexed dataset git-annex replaces that file with a *symlink* to
    ``<main>/.git/worktrees/<name>``, which ``is_dir()`` follows.
    """
    result = git(
        path, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir",
    )
    if result.returncode != 0:
        return "unknown"

    lines = result.stdout.splitlines()
    if len(lines) != 2:
        return "unknown"

    try:
        git_dir = Path(lines[0]).resolve()
        common_dir = Path(lines[1]).resolve()
    except OSError:
        return "unknown"

    return "main" if git_dir == common_dir else "linked"


def is_main_worktree(path: Path) -> bool:
    """
    Whether ``path`` is some repository's own checkout rather than a worktree.

    ``git worktree list`` reports the main working tree alongside the linked
    ones, so a branch lookup can land on it -- and deleting it means deleting
    the dataset.

    Only a confirmed main working tree is refused. ``"unknown"`` is not: a
    registration whose directory was removed by other means must stay
    cleanable, and a path git cannot resolve is never the dataset this guard
    protects, because a dataset is a repository by definition.
    """
    return _worktree_kind(path) == "main"


def _find_worktree_by_branch(repo_path: Path, branch: str) -> Path | None:
    """
    Find a *linked* non-bare worktree checking out the given branch.

    The main working tree is skipped: it is the dataset, not a worktree of it,
    and `git worktree remove` refuses it -- after which the fallback below
    would have deleted it outright. Note this holds for *any* main working
    tree in the listing, not just ``repo_path``: run from inside a worktree,
    the checkout it was created from appears here like any other entry.
    """
    for entry in git_worktree_list(repo_path):
        if entry.branch != branch or entry.bare:
            continue
        if is_main_worktree(entry.path):
            continue
        return entry.path
    return None


def _git_worktree_remove(repo_path: Path, worktree_path: Path) -> str:
    """
    Delete a worktree, uncommitted changes included. Tries `git worktree
    remove --force` first; if that fails (e.g. .git is a directory instead of
    a gitlink file, common in DataLad), falls back to deleting the directory
    and pruning. Returns error message or empty string.
    """
    if is_main_worktree(worktree_path):
        # Never reachable through the normal resolution path, which filters
        # main working trees out -- but this is the guard that makes the
        # rmtree fallback below safe, so it stays.
        return f"refusing to delete {worktree_path}: it is the main working tree"

    result = git(repo_path, "worktree", "remove", "--force", str(worktree_path))
    if result.returncode == 0:
        return ""

    # Fallback: delete directory manually and prune. Reached when `git
    # worktree remove` fails on a DataLad repo whose .git is a directory
    # rather than a gitlink file, or on a worktree containing submodules.
    if worktree_path.exists():
        try:
            shutil.rmtree(worktree_path)
        except OSError as e:
            return f"failed to delete {worktree_path}: {e}"
        git_worktree_prune(repo_path)
        return ""

    return result.stderr.strip()


def _predict(
    targets: list[DeleteTarget], delete_branch: bool,
) -> Iterator[WorktreeReport]:
    """
    What deleting ``targets`` would do, without doing it.

    Runs after the pre-flight, which is where every refusal comes from, so
    everything here would be deleted.
    """
    for t in targets:
        yield t.report(WorktreeResult.SKIPPED_DRY_RUN, "would delete")
        if delete_branch and t.branch:
            yield t.report(WorktreeResult.SKIPPED_DRY_RUN, f"would delete branch '{t.branch}'")


def _git_branch_delete(repo_path: Path, branch: str, force: bool = False) -> str:
    """
    Delete a branch. Uses -d (safe) by default, -D (force) if force=True.
    Returns error message or empty string.
    """
    result = git(repo_path, "branch", "-D" if force else "-d", branch)
    if result.returncode != 0:
        return result.stderr.strip()
    return ""


@dataclass
class DeleteTarget:
    """A resolved worktree target for deletion."""
    dataset_path: str   # relative path (or "." for superds)
    repo_path: Path     # path to the original repository
    worktree_path: Path # path to the worktree to delete
    branch: str         # branch name (or "" if unknown)

    def report(self, result: WorktreeResult, message: str = "") -> WorktreeReport:
        return WorktreeReport(
            dataset_path=self.dataset_path,
            source=self.repo_path,
            destination=self.worktree_path,
            result=result,
            branch=self.branch,
            message=message,
        )


def _no_worktree(
    dataset_path: str, repo_path: Path, destination: Path, message: str, branch: str = "",
) -> WorktreeReport:
    return WorktreeReport(
        dataset_path=dataset_path, source=repo_path, destination=destination,
        result=WorktreeResult.SKIPPED_NO_WORKTREE, branch=branch, message=message,
    )


def resolve_delete_targets(
    superds_path: Path,
    target: str,
) -> tuple[list[DeleteTarget], list[WorktreeReport]]:
    """
    Resolve which worktrees would be deleted, without deleting anything.

    Returns
    -------
    targets : list[DeleteTarget]
        Worktrees that would be deleted, deepest-first.
    skipped : list[WorktreeReport]
        Datasets where no matching worktree was found.
    """
    superds_path = validate_superds(superds_path)
    by_path = Path(target).exists()
    worktree_root = Path(target).resolve()

    targets: list[DeleteTarget] = []
    skipped: list[WorktreeReport] = []
    # Deepest first, so children are deleted before their parents
    for dataset_path, repo_path in reversed(dataset_repos(superds_path)):
        if not by_path:
            wt_path = _find_worktree_by_branch(repo_path, target)
            if wt_path is None:
                skipped.append(_no_worktree(dataset_path, repo_path, repo_path,
                                            f"no worktree on branch '{target}'", target))
            else:
                targets.append(DeleteTarget(dataset_path, repo_path, wt_path, target))
            continue

        wt_path = worktree_root / dataset_path
        if is_main_worktree(wt_path):
            skipped.append(_no_worktree(dataset_path, repo_path, wt_path,
                                        f"{wt_path} is the main working tree, not a worktree"))
            continue
        found = _find_worktree_by_path(repo_path, wt_path)
        if found is None:
            skipped.append(_no_worktree(dataset_path, repo_path, wt_path,
                                        f"no worktree at {wt_path}"))
        else:
            targets.append(
                DeleteTarget(dataset_path, repo_path, found.path, found.branch or "")
            )

    return targets, skipped


def _refusals(
    superds_path: Path, target: str, targets: list[DeleteTarget],
) -> list[WorktreeReport]:
    """
    Why ``target`` may not be deleted from ``superds_path``, if it may not.

    Only a worktree of this dataset is deleted, and only when it isn't part
    of a superdataset's worktree -- the same rule ``add`` applies before it
    replaces one, -f or not. Named by branch, every dataset's worktree on it
    must be part of this dataset's: a subdataset's worktree on that branch
    elsewhere is not this command's to delete.
    """
    if Path(target).exists():
        refusal = path_refusal(superds_path, Path(target))
        if refusal is None:
            return []
        return [WorktreeReport(
            dataset_path=".", source=superds_path,
            destination=Path(target).resolve(), result=WorktreeResult.FAILED,
            branch="", message=refusal,
        )]
    root = next((t.worktree_path for t in targets if t.dataset_path == "."), None)
    if root is not None and enclosing_worktree(root) is not None:
        root = None
    return [
        t.report(WorktreeResult.FAILED, branch_refusal(target, t.worktree_path))
        for t in targets
        if root is None
        or t.worktree_path.resolve() != (root / t.dataset_path).resolve()
    ]


def delete_nested_worktrees(
    superds_path: Path,
    target: str,
    delete_branch: bool = True,
    force: bool = False,
    dry_run: bool = False,
) -> Iterator[WorktreeReport]:
    """
    Delete nested worktrees by path or branch name.

    If ``target`` is an existing directory path, deletes the worktree at that
    path for each dataset. If ``target`` is a branch name, finds and deletes
    worktrees checking out that branch.

    Processes subdatasets deepest-first (reverse order) so children are
    deleted before parents.

    Parameters
    ----------
    superds_path : Path
        Path to the root of the superdataset.
    target : str
        Either a worktree path or a branch name.
    delete_branch : bool
        If True (the default), also delete the branch (using safe
        ``git branch -d``).
    force : bool
        Delete despite commits the main checkout lacks, and use ``-D`` for
        branch deletion.

    Yields
    ------
    WorktreeReport
        One report per dataset processed.
    """
    targets, skipped = resolve_delete_targets(superds_path, target)
    refused = _refusals(superds_path, target, targets)
    if refused:
        yield from refused
        return
    yield from skipped

    # ── Pre-flight: all-or-nothing, like add ─────────────────────────────
    # Refuses on commits the main checkout lacks, and on nothing else:
    # uncommitted changes are discarded, as add discards them when it
    # replaces a worktree.
    if not force:
        by_path = {t.dataset_path: t for t in targets}
        # A kept branch keeps its commits, so only a worktree whose commits
        # go with it is checked: its branch is deleted, or it has none.
        refused = unmerged_worktrees([
            (t.dataset_path, t.repo_path, t.worktree_path) for t in targets
            if delete_branch or not t.branch
        ])
        if refused:
            for dataset_path, message in refused:
                yield by_path[dataset_path].report(WorktreeResult.FAILED, message)
            return

    # -n stops here, so it refuses exactly what the real run refuses.
    if dry_run:
        yield from _predict(targets, delete_branch)
        return

    for t in targets:
        # Deleting can take minutes (a large untracked tree, a busy disk);
        # without this the terminal shows nothing until it's done.
        yield t.report(WorktreeResult.STARTING, "deleting")
        err = _git_worktree_remove(t.repo_path, t.worktree_path)
        if err:
            yield t.report(WorktreeResult.FAILED, err)
            continue
        yield t.report(WorktreeResult.DELETED)

        if delete_branch and t.branch:
            err = _git_branch_delete(t.repo_path, t.branch, force=force)
            yield (t.report(WorktreeResult.FAILED, f"branch delete failed: {err}") if err
                   else t.report(WorktreeResult.DELETED_BRANCH))

    for repo_path in {t.repo_path for t in targets}:
        git_worktree_prune(repo_path)
