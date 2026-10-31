"""Tests for DataLad command interfaces."""

from __future__ import annotations

from pathlib import Path

import pytest

try:
    from datalad.interface.base import Interface

    from datalad_worktree.dl_command import WorktreeAdd, WorktreeDelete, WorktreeList

    # Verify these are real DataLad Interface classes, not stubs
    HAS_DATALAD = issubclass(WorktreeAdd, Interface)
except (ImportError, TypeError):
    HAS_DATALAD = False

pytestmark = pytest.mark.skipif(
    not HAS_DATALAD,
    reason="DataLad not installed",
)


def _call_interface(cls, **kwargs):
    """Call a DataLad Interface class and collect results."""
    kwargs.setdefault("result_renderer", "disabled")
    return list(cls.__call__(**kwargs))


class TestWorktreeAdd:
    def test_basic_creation(self, superds: dict):
        """Creating nested worktrees yields one 'ok' result dict per dataset,
        with the DataLad-specific fields set."""
        wt_path = superds["wt_location"] / "dl-add"
        results = _call_interface(
            WorktreeAdd,
            worktree_path=str(wt_path),
            branch="feat/dl-add",
            dataset=str(superds["super"]),
        )
        assert [r["result"] for r in results].count("CREATED") == 4
        assert wt_path.is_dir()
        assert (wt_path / "sub-01" / ".git").exists()

        for res in results:
            assert res["action"] == "worktree-add"
            assert "path" in res
            assert "branch" in res
            assert "dataset_path" in res
            assert "worktree_root" in res
            assert res["type"] == "dataset"

    def test_replacing_a_worktree_is_not_an_error(self, superds: dict):
        """add deletes the old worktree first, and says so; that is no failure."""
        wt_path = superds["wt_location"] / "dl-replace"
        for _ in range(2):
            results = _call_interface(
                WorktreeAdd, worktree_path=str(wt_path), branch="runs",
                dataset=str(superds["super"]), on_failure="ignore",
            )

        assert [r for r in results if r["status"] == "error"] == []

    def test_preflight_failure(self, superds: dict, tmp_path: Path):
        """Pre-flight failure produces error status results."""
        from tests.conftest import _git

        sub01 = superds["sub01"]
        conflict_wt = tmp_path / "conflict"
        _git(sub01, "worktree", "add", "-b", "conflict-dl", str(conflict_wt))

        wt_path = superds["wt_location"] / "dl-preflight"
        results = _call_interface(
            WorktreeAdd,
            worktree_path=str(wt_path),
            branch="conflict-dl",
            dataset=str(superds["super"]),
            on_failure="ignore",
        )
        errors = [r for r in results if r["status"] == "error"]
        assert len(errors) >= 1
        assert not wt_path.exists()


def _shown(monkeypatch) -> list[str]:
    """Collect what the DataLad renderers print."""
    from types import SimpleNamespace

    from datalad_worktree import dl_command

    shown: list[str] = []
    monkeypatch.setattr(dl_command, "ui", SimpleNamespace(message=shown.append))
    return shown


def test_list_shows_each_worktree(superds: dict, monkeypatch):
    wt = superds["wt_location"] / "dl-list"
    _call_interface(WorktreeAdd, worktree_path=str(wt), branch="feat/list",
                    dataset=str(superds["super"]))
    results = _call_interface(WorktreeList, dataset=str(superds["super"]))

    shown = _shown(monkeypatch)
    WorktreeList.custom_result_summary_renderer(results)

    assert "feat/list" in shown
    for rel in (".", "sub-01", "sub-01/derivatives", "sub-02"):
        assert any(line.endswith(str(wt / rel)) for line in shown), rel


class TestWorktreeDelete:
    def _setup_worktrees(self, superds, name, branch):
        _call_interface(
            WorktreeAdd,
            worktree_path=str(superds["wt_location"] / name),
            branch=branch,
            dataset=str(superds["super"]),
        )

    def test_delete_by_branch(self, superds: dict):
        """Delete by branch, and check the result-dict shape while at it."""
        self._setup_worktrees(superds, "dl-rm", "feat/dl-rm")

        results = _call_interface(
            WorktreeDelete,
            target="feat/dl-rm",
            dataset=str(superds["super"]),
        )
        assert [r["result"] for r in results].count("DELETED") == 4
        # the branch goes by default
        assert [r["result"] for r in results].count("DELETED_BRANCH") == 4
        assert not (superds["wt_location"] / "dl-rm").exists()

        for res in results:
            assert res["action"] == "worktree-delete"
            assert "path" in res
            assert "status" in res
            assert "branch" in res
            assert "dataset_path" in res
            assert res["type"] == "dataset"



@pytest.mark.parametrize("cls", [WorktreeAdd, WorktreeDelete], ids=["add", "delete"])
def test_dry_run_summary_counts_each_dataset_once(superds: dict, monkeypatch, cls):
    """
    The summary counts worktrees, as the CLI's does.

    Over an existing worktree, `add -n` also reports replacing it, and
    `delete -n` also reports deleting each branch; neither is a worktree.
    """
    wt = superds["wt_location"] / "runs"
    _call_interface(WorktreeAdd, worktree_path=str(wt), branch="runs",
                    dataset=str(superds["super"]))
    target = (dict(worktree_path=str(wt), branch="runs") if cls is WorktreeAdd
              else dict(target="runs"))
    results = _call_interface(cls, dataset=str(superds["super"]), dry_run=True,
                              **target)

    shown = _shown(monkeypatch)
    cls.custom_result_summary_renderer(results)

    verb = "created" if cls is WorktreeAdd else "deleted"
    assert shown[-1].startswith(f"4 would be {verb}"), shown
