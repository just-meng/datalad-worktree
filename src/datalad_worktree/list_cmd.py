"""
List command: show all worktrees for a dataset hierarchy.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from datalad_worktree.core import (
    GitWorktreeEntry,
    git_worktree_list,
    git_worktree_prune,
    validate_superds,
)
from datalad_worktree.discovery import dataset_repos


@dataclass
class DatasetWorktrees:
    """All worktrees for a single dataset in the hierarchy."""
    dataset_path: str  # relative path (or "." for superds)
    source: Path
    worktrees: list[GitWorktreeEntry]


def list_nested_worktrees(
    superds_path: Path,
) -> list[DatasetWorktrees]:
    """
    List all worktrees for the superdataset and all installed subdatasets.

    Prunes each dataset first, so a worktree directory removed some other
    way (e.g. ``rm -rf`` instead of ``worktree delete``) drops out of the
    listing instead of lingering as a stale entry.

    Returns
    -------
    list[DatasetWorktrees]
        One entry per dataset, each containing its worktree list.
    """
    results: list[DatasetWorktrees] = []
    for dataset_path, repo in dataset_repos(validate_superds(superds_path)):
        git_worktree_prune(repo)
        results.append(DatasetWorktrees(dataset_path, repo, git_worktree_list(repo)))
    return results


def extra_worktrees(
    results: list[DatasetWorktrees],
) -> Iterator[tuple[str, GitWorktreeEntry, bool]]:
    """
    ``(dataset_path, worktree, is_main)`` for every worktree, and the
    superdataset's own checkout to head the main group.

    The subdatasets' own checkouts are left out. Listed whenever their
    dataset had a worktree anywhere, they made the main group grow with
    every unrelated worktree; their paths follow from the superdataset's
    anyway. The superdataset's checkout stays: it is the root the main group
    is found by, without which the hierarchy's datasets were taken for
    worktrees made from subdatasets. A hierarchy without worktrees lists
    nothing.
    """
    found = [
        (ds_wt.dataset_path, wt, wt.path.resolve() == ds_wt.source.resolve())
        for ds_wt in results for wt in ds_wt.worktrees if not wt.bare
    ]
    if all(is_main for _, _, is_main in found):
        return
    for dataset_path, wt, is_main in found:
        if not is_main or dataset_path == ".":
            yield dataset_path, wt, is_main


# Stand-in branch name for a worktree with no branch checked out.
DETACHED_LABEL = "(detached)"

# (dataset_path, worktree_path, branch, is_main)
WorktreeEntry = tuple[str, Path, str, bool]
MainGroup = list[tuple[str, Path, str]]
BranchGroups = dict[str, list[tuple[str, Path, str]]]


def group_by_branch(
    entries: Iterable[WorktreeEntry],
) -> tuple[MainGroup, BranchGroups, BranchGroups, str | None]:
    """
    Group worktree entries by the hierarchy each one sits in.

    A worktree is grouped by the *superdataset worktree it lives under*, not
    by its own branch. A subdataset checked out on a detached HEAD -- which is
    what ``git worktree add`` leaves behind when a superdataset worktree
    records a subdataset commit that is not any branch's tip -- therefore
    appears alongside its siblings and is annotated, the way the main group
    already handles a subdataset whose branch differs from the
    superdataset's. Listing it in a separate ``(detached)`` section instead
    split one hierarchy across two places.

    A worktree under none of the superdataset's worktrees was made from a
    subdataset (or by hand). Listing it under its own branch, like the
    superdataset's hierarchies, made it look like one of them (#51), so it
    is kept apart.

    Returns each dataset's main worktree, the extra worktrees grouped by the
    branch of the superdataset worktree they belong to, the worktrees made
    from subdatasets grouped by their own branch, and the superdataset's own
    branch (or None if it has no worktree).
    """
    collected = list(entries)

    # Superdataset worktrees define the groups.
    roots: dict[Path, str] = {
        worktree_path.resolve(): branch
        for dataset_path, worktree_path, branch, _is_main in collected
        if dataset_path == "."
    }
    main_root: Path | None = None
    super_branch: str | None = None
    for dataset_path, worktree_path, branch, is_main in collected:
        if dataset_path == "." and is_main:
            main_root = worktree_path.resolve()
            super_branch = branch

    def root_of(worktree_path: Path) -> Path | None:
        """The innermost superdataset worktree this path belongs to."""
        resolved = worktree_path.resolve()
        candidates = [
            root for root in roots
            if resolved == root or root in resolved.parents
        ]
        return max(candidates, key=lambda r: len(str(r))) if candidates else None

    main_group: MainGroup = []
    branch_groups: BranchGroups = defaultdict(list)
    subdataset_groups: BranchGroups = defaultdict(list)
    for dataset_path, worktree_path, branch, _is_main in collected:
        root = root_of(worktree_path)
        entry = (dataset_path, worktree_path, branch)
        if root is None:
            subdataset_groups[branch].append(entry)
        elif root == main_root:
            main_group.append(entry)
        else:
            branch_groups[roots[root]].append(entry)

    return main_group, branch_groups, subdataset_groups, super_branch


def branch_order(branch_groups: BranchGroups) -> list[str]:
    """
    Section order for ``list``: named branches alphabetically, detached last.

    A ``(detached)`` heading only occurs among the worktrees made from
    subdatasets, so it is rare -- but sorting the headings directly would put
    it first, since "(" precedes any letter.
    """
    named = sorted(b for b in branch_groups if b != DETACHED_LABEL)
    return named + ([DETACHED_LABEL] if DETACHED_LABEL in branch_groups else [])


def annotation(branch: str, group_branch: str | None) -> str:
    """
    Suffix marking a dataset whose branch differs from its group's.

    Returns "" when it agrees. ``DETACHED_LABEL`` is already parenthesised,
    so it is not wrapped again -- that produced ``((detached))``.
    """
    if branch == group_branch:
        return ""
    return f" {branch}" if branch.startswith("(") else f" ({branch})"


def column_width(main_group: MainGroup, *branch_groups: BranchGroups) -> int:
    """Column width to align the dataset-path label in ``list`` output."""
    paths = [p for p, _, _ in main_group] + [
        p for groups in branch_groups for entries in groups.values()
        for p, _, _ in entries
    ]
    return max(len(p) for p in paths) + 2 if paths else 20


# Title of the section listing worktrees made from subdatasets.
SUBDATASET_SECTION = "made from subdatasets"


def listing(entries: Iterable[WorktreeEntry]) -> list[tuple[str, str, str]]:
    """
    The lines ``list`` prints, as ``(kind, text, note)``, for both front-ends.

    ``kind`` is "heading" (a branch), "entry" (a worktree) or "section"
    (the title before the worktrees made from subdatasets). The main
    checkout's group comes first, then one per branch, then that section.
    The note marks a dataset whose branch differs from its group's, and is
    shown dimmed.
    """
    main_group, branch_groups, subdataset_groups, super_branch = group_by_branch(entries)
    width = column_width(main_group, branch_groups, subdataset_groups)
    groups = [(super_branch or "(unknown)", super_branch, main_group)] if main_group else []
    groups += [(b, b, branch_groups[b]) for b in branch_order(branch_groups)]

    lines: list[tuple[str, str, str]] = []

    def add(heading: str, group_branch: str | None, members) -> None:
        lines.append(("heading", heading, ""))
        lines.extend(
            ("entry", f"  {ds_path:<{width}}{wt_path}", annotation(branch, group_branch))
            for ds_path, wt_path, branch in members
        )

    for group in groups:
        add(*group)
    if subdataset_groups:
        lines.append(("section", SUBDATASET_SECTION, ""))
        for b in branch_order(subdataset_groups):
            add(b, b, subdataset_groups[b])
    return lines
