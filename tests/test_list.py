"""Tests for the list command."""

from __future__ import annotations

import shutil
from pathlib import Path

from datalad_worktree.add import create_nested_worktrees
from datalad_worktree.core import WorktreeResult
from datalad_worktree.list_cmd import (
    DETACHED_LABEL,
    SUBDATASET_SECTION,
    extra_worktrees,
    group_by_branch,
    list_nested_worktrees,
    listing,
)


def _create_worktrees(superds: dict, name: str, branch: str) -> Path:
    """Helper: create nested worktrees and return the root path."""
    wt_path = superds["wt_location"] / name
    reports = list(create_nested_worktrees(
        superds_path=superds["super"],
        worktree_path=wt_path,
        branch=branch,
    ))
    assert not [r for r in reports if r.result == WorktreeResult.FAILED]
    return wt_path


DATASETS = (".", "sub-01", "sub-01/derivatives", "sub-02")


def _worktree_counts(superds: dict) -> dict[str, int]:
    return {
        ds_wt.dataset_path: sum(not w.bare for w in ds_wt.worktrees)
        for ds_wt in list_nested_worktrees(superds["super"])
    }


class TestListNestedWorktrees:

    def test_lists_extra_worktrees(self, superds: dict):
        """Every dataset of the hierarchy, each with its checkout and the new worktree."""
        _create_worktrees(superds, "list-test", "feat/list")

        assert _worktree_counts(superds) == dict.fromkeys(DATASETS, 2)

    def test_subdataset_worktrees_listed_apart(self, superds: dict):
        """
        #51: a worktree made from a subdataset is listed after the
        superdataset's hierarchy, in a section of its own -- also when the
        superdataset has no worktree, whose checkout then still heads the list.
        The main group is only that checkout: the subdatasets' own checkouts
        don't join it because some worktree was made from them.
        """
        reports = list(create_nested_worktrees(
            superds_path=superds["super"] / "sub-01",
            worktree_path=superds["wt_location"] / "sub-wt",
            branch="feat/sub",
        ))
        assert not [r for r in reports if r.result == WorktreeResult.FAILED]

        entries = (
            (ds, wt.path, wt.branch or DETACHED_LABEL, is_main)
            for ds, wt, is_main in extra_worktrees(list_nested_worktrees(superds["super"]))
        )
        lines = [(kind, text.split()[0]) for kind, text, _ in listing(entries)]

        assert lines == [
            ("heading", "master"), ("entry", "."),
            ("section", SUBDATASET_SECTION.split()[0]),
            ("heading", "feat/sub"), ("entry", "sub-01"),
            ("entry", "sub-01/derivatives"),
        ]

    def test_prunes_externally_deleted_worktree(self, superds: dict):
        """A worktree directory removed outside the tool (e.g. `rm -rf`
        instead of `worktree delete`) drops out of the listing instead of
        lingering as a stale entry."""
        wt_path = _create_worktrees(superds, "prune-test", "feat/prune")

        shutil.rmtree(wt_path)

        assert _worktree_counts(superds) == dict.fromkeys(DATASETS, 1)


# ── Grouping (issue #13) ─────────────────────────────────────────────────────


class TestGroupByBranch:
    """
    A worktree is grouped by the hierarchy it sits in, not by its own branch.

    Reproduces the reported layout: a superdataset worktree on 'runs' whose
    `code` subdataset is on a detached HEAD. That `code` belongs under 'runs',
    annotated -- not in a separate '(detached)' section.
    """

    def _entries(self):
        main = Path("/ds")
        runs = Path("/wt/runs")
        return [
            (".", main, "master", True),
            ("code", main / "code", DETACHED_LABEL, True),
            (".", runs, "runs", False),
            ("code", runs / "code", DETACHED_LABEL, False),
            ("inputs/raw", runs / "inputs/raw", "runs", False),
        ]

    def test_detached_subdataset_joins_its_hierarchy(self):
        _main, branch_groups, _sub, _super = group_by_branch(self._entries())

        assert DETACHED_LABEL not in branch_groups
        assert sorted(branch_groups) == ["runs"]
        assert ("code", Path("/wt/runs/code"), DETACHED_LABEL) \
            in branch_groups["runs"]

    def test_main_group_keeps_the_main_checkout(self):
        main_group, _groups, _sub, super_branch = group_by_branch(self._entries())

        assert super_branch == "master"
        assert [p for p, _, _ in main_group] == [".", "code"]
