"""Tests for the delete command."""

from __future__ import annotations

from pathlib import Path

from datalad_worktree.add import create_nested_worktrees
from datalad_worktree.core import WorktreeResult
from datalad_worktree.delete import (
    _git_worktree_remove,
    delete_nested_worktrees,
    is_main_worktree,
)
import pytest
from datalad.api import create
from datalad.distribution.dataset import Dataset

from tests.conftest import _git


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


class TestDeleteByPath:
    def test_deepest_first_ordering(self, superds: dict):
        """Worktrees are deleted deepest-first (children before parents)."""
        wt_path = _create_worktrees(superds, "rm-order", "feat/rm-order")

        reports = list(delete_nested_worktrees(
            superds_path=superds["super"],
            target=str(wt_path),
        ))
        deleted_paths = [
            r.dataset_path for r in reports
            if r.result == WorktreeResult.DELETED
        ]
        # sub-01/derivatives must come before sub-01, and both before "."
        assert deleted_paths.index("sub-01/derivatives") < deleted_paths.index("sub-01")
        assert deleted_paths.index("sub-01") < deleted_paths.index(".")
        assert deleted_paths.index("sub-02") < deleted_paths.index(".")

    def test_progress_before_each_deletion(self, superds: dict):
        """Each deletion is announced before it starts, since it can take minutes."""
        wt_path = _create_worktrees(superds, "rm-progress", "feat/rm-progress")

        reports = list(delete_nested_worktrees(
            superds_path=superds["super"],
            target=str(wt_path),
        ))

        steps = [(r.result, r.dataset_path, r.message) for r in reports]
        deletions = [i for i, (result, _, _) in enumerate(steps)
                     if result == WorktreeResult.DELETED]
        assert len(deletions) == 4
        for i in deletions:
            assert steps[i - 1] == (WorktreeResult.STARTING, steps[i][1], "deleting")


class TestWhatDeleteDiscards:
    def test_uncommitted_changes_are_discarded(self, superds: dict):
        """Like add: only unfetched commits refuse, uncommitted work goes."""
        wt_path = _create_worktrees(superds, "rm-dirty", "feat/rm-dirty")
        (wt_path / "staged.txt").write_text("uncommitted\n")
        _git(wt_path, "add", "staged.txt")
        (wt_path / "sub-02" / "untracked.txt").write_text("scratch\n")

        reports = list(delete_nested_worktrees(
            superds_path=superds["super"], target="feat/rm-dirty",
        ))

        assert not [r for r in reports if r.result == WorktreeResult.FAILED]
        assert not wt_path.exists()

    def test_force_delete_branch_unmerged(self, superds: dict):
        """--force uses -D to delete unmerged branches."""
        wt_path = _create_worktrees(superds, "rm-force-br", "feat/force-del")

        # Make a commit on the branch so it's "unmerged" relative to main
        (wt_path / "new-file.txt").write_text("branch-only\n")
        _git(wt_path, "add", "new-file.txt")
        _git(wt_path, "commit", "-m", "branch-only commit")

        reports = list(delete_nested_worktrees(
            superds_path=superds["super"],
            target="feat/force-del",
            delete_branch=True,
            force=True,
        ))
        assert not [r for r in reports if r.result == WorktreeResult.FAILED]
        out = _git(superds["super"], "branch", "--list", "feat/force-del")
        assert out.stdout.strip() == ""


class TestDeleteRefusesUnfetchedCommits:
    """All-or-nothing, like add: unfetched commits stop the whole delete."""

    def _with_unfetched_commit(self, superds: dict, name: str) -> Path:
        wt_path = _create_worktrees(superds, name, f"feat/{name}")
        (wt_path / "sub-02" / "new-file.txt").write_text("branch-only\n")
        _git(wt_path / "sub-02", "add", "new-file.txt")
        _git(wt_path / "sub-02", "commit", "-m", "branch-only commit")
        _git(wt_path, "add", "sub-02")
        _git(wt_path, "commit", "-m", "record sub-02")
        return wt_path

    def test_nothing_is_deleted(self, superds: dict):
        wt_path = self._with_unfetched_commit(superds, "rm-unfetched")

        reports = list(delete_nested_worktrees(
            superds_path=superds["super"], target="feat/rm-unfetched",
        ))

        failed = [r for r in reports if r.result == WorktreeResult.FAILED]
        assert sorted(r.dataset_path for r in failed) == [".", "sub-02"]
        assert all("unmerged work" in r.message for r in failed)
        assert not [r for r in reports if r.result in (
            WorktreeResult.DELETED, WorktreeResult.DELETED_BRANCH)]
        for dataset in (".", "sub-01", "sub-01/derivatives", "sub-02"):
            assert (wt_path / dataset / ".git").exists(), dataset

    def test_a_kept_branch_keeps_the_commits_so_it_deletes(self, superds: dict):
        wt_path = self._with_unfetched_commit(superds, "rm-keep")

        reports = list(delete_nested_worktrees(
            superds_path=superds["super"], target="feat/rm-keep",
            delete_branch=False,
        ))

        assert not [r for r in reports if r.result == WorktreeResult.FAILED]
        assert not wt_path.exists()
        assert _git(superds["sub02"], "branch", "--list",
                    "feat/rm-keep").stdout.strip()

    def test_a_kept_branch_does_not_cover_a_detached_head(self, superds: dict):
        """No branch holds a detached commit, so --keep-branch cannot keep it."""
        wt_path = _create_worktrees(superds, "rm-detached", "feat/rm-detached")
        sub02 = wt_path / "sub-02"
        _git(sub02, "checkout", "-q", "--detach")
        (sub02 / "new-file.txt").write_text("on no branch\n")
        _git(sub02, "add", "new-file.txt")
        _git(sub02, "commit", "-m", "detached commit")
        detached = _git(sub02, "rev-parse", "HEAD").stdout.strip()

        reports = list(delete_nested_worktrees(
            superds_path=superds["super"], target=str(wt_path),
            delete_branch=False,
        ))

        failed = [r for r in reports if r.result == WorktreeResult.FAILED]
        assert [r.dataset_path for r in failed] == ["sub-02"]
        assert "detached HEAD" in failed[0].message
        assert not [r for r in reports if r.result == WorktreeResult.DELETED]
        assert _git(sub02, "rev-parse", "HEAD").stdout.strip() == detached


class TestDeleteWithDeleteBranch:
    def test_deletes_branch_by_default(self, superds: dict):
        wt_path = _create_worktrees(superds, "rm-delbr", "feat/del-branch")

        reports = list(delete_nested_worktrees(
            superds_path=superds["super"],
            target="feat/del-branch",
        ))
        deleted_branches = [
            r for r in reports if r.result == WorktreeResult.DELETED_BRANCH
        ]
        assert len(deleted_branches) == 4
        assert not wt_path.exists()

        # Verify the branch is gone
        out = _git(superds["super"], "branch", "--list", "feat/del-branch")
        assert out.stdout.strip() == ""


# ── Never delete the main working tree ───────────────────────────────────────


@pytest.fixture()
def text2git_ds(tmp_path: Path) -> Path:
    """
    A dataset whose content lives in git, not the annex.

    Deliberately not the annexed fixture: a `shutil.rmtree` over an annexed
    dataset trips on mode-555 annex object directories and fails partway, so an
    annexed dataset survived this bug by accident. A text2git dataset -- what
    `datalad create -c text2git` and no-annex code datasets look like -- has no
    such directories and was deleted outright.
    """
    ds_path = tmp_path / "code-ds"
    create(path=str(ds_path), cfg_proc=["text2git"], result_renderer="disabled")
    (ds_path / "precious.txt").write_text("the whole dataset\n")
    Dataset(str(ds_path)).save(message="init", result_renderer="disabled")
    return ds_path


def _plain_submodule(tmp_path: Path) -> Path:
    """
    A subdataset added with plain `git submodule add`: a main checkout whose
    `.git` is a gitlink *file*, exactly like a linked worktree's. DataLad
    keeps subdataset git dirs in place, which is why the DataLad fixtures
    cannot produce this layout.
    """
    ident = ("-c", "user.email=t@e.st", "-c", "user.name=test")
    for name in ("sub", "super"):
        (tmp_path / name).mkdir(parents=True)
        _git(tmp_path / name, "init", "-q")
        (tmp_path / name / "README").write_text("x\n")
        _git(tmp_path / name, "add", "-A")
        _git(tmp_path / name, *ident, "commit", "-qm", "init")
    _git(tmp_path / "super", "-c", "protocol.file.allow=always",
         "submodule", "add", "-q", str(tmp_path / "sub"), "code")
    _git(tmp_path / "super", *ident, "commit", "-qm", "add sub")
    assert (tmp_path / "super" / "code" / ".git").is_file()   # the trap
    return tmp_path / "super" / "code"


@pytest.mark.parametrize("case, is_main", [
    ("the main checkout", True),
    # `unknown`, not `main`: a stale registration must stay cleanable
    ("a path git cannot resolve", False),
    ("a linked worktree", False),
    # Classification must read git's semantics, not the layout on disk.
    ("a submodule with a gitlink file", True),
])
def test_is_main_worktree(text2git_ds: Path, tmp_path: Path, case: str, is_main: bool):
    if case == "the main checkout":
        path = text2git_ds
    elif case == "a path git cannot resolve":
        path = text2git_ds / "nope"
    elif case == "a linked worktree":
        path = text2git_ds.parent / "wt-linked"
        list(create_nested_worktrees(superds_path=text2git_ds, worktree_path=path,
                                     branch="runs"))
    else:
        path = _plain_submodule(tmp_path / "plain")

    assert is_main_worktree(path) is is_main


@pytest.mark.parametrize("run_from", ["main checkout", "worktree"])
@pytest.mark.parametrize("by", ["branch", "path"])
def test_delete_never_removes_the_main_checkout(text2git_ds: Path, run_from: str, by: str):
    """
    Whichever way it is named, and wherever delete runs from, the main
    checkout is never deleted: by branch it is skipped as not a worktree, by
    path refused as the main checkout.

    The regression destroyed the dataset and reported DELETED. Run from a
    worktree, the checkout it was created from is just another entry in
    `git worktree list`, so identifying the main working tree as "the
    repository this command was resolved against" called the real one
    linked, and the rmtree fallback deleted it.
    """
    resolve_against = text2git_ds
    if run_from == "worktree":
        resolve_against = text2git_ds.parent / "wt-runs"
        list(create_nested_worktrees(superds_path=text2git_ds,
                                     worktree_path=resolve_against, branch="runs"))
    main_branch = _git(text2git_ds, "branch", "--show-current").stdout.strip()

    reports = list(delete_nested_worktrees(
        superds_path=resolve_against,
        target=main_branch if by == "branch" else str(text2git_ds),
    ))

    expected = (WorktreeResult.SKIPPED_NO_WORKTREE if by == "branch"
                else WorktreeResult.FAILED)
    assert [r.result for r in reports] == [expected]
    assert (text2git_ds / "precious.txt").exists()
    assert (text2git_ds / ".git").exists()


class TestMainWorktreeIsNeverDeleted:
    def test_remove_helper_refuses_it_directly(self, text2git_ds: Path):
        """Defence in depth: the guard that makes the rmtree fallback safe."""
        err = _git_worktree_remove(text2git_ds, text2git_ds)

        assert "main working tree" in err
        assert (text2git_ds / "precious.txt").exists()

    def test_a_sibling_worktree_still_deletes(self, text2git_ds: Path):
        """The guard must not block deleting a worktree from another one."""
        wt = text2git_ds.parent / "wt-runs"
        sibling = text2git_ds.parent / "wt-other"
        for path, branch in ((wt, "runs"), (sibling, "other")):
            list(create_nested_worktrees(
                superds_path=text2git_ds, worktree_path=path, branch=branch,
            ))

        reports = list(delete_nested_worktrees(superds_path=wt, target="other"))

        assert any(r.result == WorktreeResult.DELETED for r in reports)
        assert not sibling.exists()
        assert (text2git_ds / "precious.txt").exists()
        assert wt.exists()

    def test_add_force_pointed_at_the_main_checkout_does_not_destroy_it(
        self, text2git_ds: Path,
    ):
        """
        `add` replaces worktrees through `delete_nested_worktrees`, so the same
        guard is what stops it deleting the dataset it was pointed at. Tested
        with `discard_unmerged`, the strongest form: nothing lifts this guard.
        """
        reports = list(create_nested_worktrees(
            superds_path=text2git_ds,
            worktree_path=text2git_ds,
            branch="runs",
            discard_unmerged=True,
        ))

        assert not [r for r in reports if r.result == WorktreeResult.DELETED]
        assert (text2git_ds / "precious.txt").exists()
        assert (text2git_ds / ".git").exists()


class TestDeleteDryRun:
    """-n reports what delete would do, refusals included, and changes nothing."""

    def test_changes_nothing(self, superds: dict):
        wt_path = _create_worktrees(superds, "rm-dry", "feat/rm-dry")

        reports = list(delete_nested_worktrees(
            superds_path=superds["super"], target="feat/rm-dry", dry_run=True,
        ))

        would = [r.message for r in reports
                 if r.result == WorktreeResult.SKIPPED_DRY_RUN]
        assert would.count("would delete") == 4
        assert would.count("would delete branch 'feat/rm-dry'") == 4
        assert wt_path.exists()
        assert _git(superds["super"], "branch", "--list", "feat/rm-dry").stdout.strip()

    def test_predicts_the_unmerged_branch_refusal(self, superds: dict):
        wt_path = _create_worktrees(superds, "rm-dry-br", "feat/rm-dry-br")
        (wt_path / "new-file.txt").write_text("branch-only\n")
        _git(wt_path, "add", "new-file.txt")
        _git(wt_path, "commit", "-m", "branch-only commit")

        reports = list(delete_nested_worktrees(
            superds_path=superds["super"], target="feat/rm-dry-br", dry_run=True,
        ))

        failed = [r for r in reports if r.result == WorktreeResult.FAILED]
        assert [r.dataset_path for r in failed] == ["."]
        assert "unmerged work" in failed[0].message
        assert not [r for r in reports
                    if r.result == WorktreeResult.SKIPPED_DRY_RUN]
