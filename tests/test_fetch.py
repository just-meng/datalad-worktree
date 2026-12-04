"""Tests for fetching a worktree's results into the main checkout."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from datalad.api import create, install
from datalad.distribution.dataset import Dataset

from datalad_worktree.add import create_nested_worktrees
from datalad_worktree.cli import main as main_cli
from datalad_worktree.core import WorktreeResult
from datalad_worktree.fetch import fetch_nested_worktrees, resolve_fetch_source

# Snakemake's declared output is the *directory*, and the job writes two
# levels down inside it -- the layout in which git never moves the mtime
# that decides staleness.
DECLARED_OUTPUT = "derived/vis/ses-A"
OUTPUT_FILE = "derived/vis/ses-A/heatmaps/a.png"
INPUT_FILE = "inputs/scan.nwb"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True,
    )


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _looks_stale(base: Path) -> bool:
    """The question snakemake asks: is the declared output older than its input?"""
    return (os.lstat(base / DECLARED_OUTPUT).st_mtime_ns
            < os.lstat(base / INPUT_FILE).st_mtime_ns)


def _rewrite(path: Path, payload: bytes) -> None:
    """Replace an annexed file, which checks out as a read-only symlink."""
    path.unlink()
    path.write_bytes(payload)


def _touch(path: Path) -> None:
    """
    Set a path's mtime to now, without following it.

    ``follow_symlinks=False`` is not optional here: annexed files check out
    as symlinks into a shared object store, so the default would stamp the
    annex object and leave the symlink -- the thing whose mtime is actually
    read -- untouched.
    """
    os.utime(path, None, follow_symlinks=False)


@pytest.fixture()
def shipping_ds(tmp_path: Path) -> dict:
    """
    A superdataset with one subdataset holding the pipeline's outputs.

    ::

        super/
        ├── inputs/scan.nwb                        the input
        └── derived/                               subdataset
            └── vis/ses-A/heatmaps/a.png           the output

    The input is left *newer* than the declared output directory, which is
    the state that makes a make-style pipeline rerun the job.
    """
    origins = tmp_path / "origins"

    derived = Dataset(
        create(path=str(origins / "derived"), result_renderer="disabled").path
    )
    (derived.pathobj / "vis/ses-A/heatmaps").mkdir(parents=True)
    (derived.pathobj / "vis/ses-A/heatmaps/a.png").write_bytes(b"\x89PNG" + b"v1" * 50)
    derived.save(message="first output", result_renderer="disabled")

    superds = Dataset(
        create(path=str(origins / "super"), result_renderer="disabled").path
    )
    (superds.pathobj / "inputs").mkdir()
    (superds.pathobj / INPUT_FILE).write_bytes(b"nwb" * 50)
    superds.save(message="add input", result_renderer="disabled")

    install(
        dataset=superds, source=str(derived.path), path="derived",
        result_renderer="disabled",
    )
    superds.save(message="add derived subdataset", result_renderer="disabled")

    time.sleep(1.1)
    _touch(superds.pathobj / INPUT_FILE)

    worktree = tmp_path / "worktrees" / "runs"
    list(create_nested_worktrees(
        superds_path=superds.pathobj, worktree_path=worktree, branch="runs",
    ))
    return {"main": superds.pathobj, "wt": worktree}


def _run_in_worktree(shipping_ds: dict, *, identical: bool) -> None:
    """Regenerate the output in the worktree, as the pipeline would."""
    wt = shipping_ds["wt"]
    time.sleep(1.1)
    _rewrite(wt / OUTPUT_FILE, b"\x89PNG" + (b"v1" if identical else b"v2") * 50)
    Dataset(str(wt / "derived")).save(message="regenerate", result_renderer="disabled")
    Dataset(str(wt)).save(message="record", result_renderer="disabled")
    # The rule touches its own declared output, because even a local run
    # never moves the grandparent directory.
    _touch(wt / DECLARED_OUTPUT)


def _fetch(shipping_ds: dict, **kwargs) -> list:
    return list(fetch_nested_worktrees(
        main_path=shipping_ds["main"], worktree_path=shipping_ds["wt"], **kwargs,
    ))


# ── The behaviour the command exists for ─────────────────────────────────────


class TestFetchShipsContent:
    def test_subdatasets_are_updated_before_the_superdataset(self, shipping_ds: dict):
        """A gitlink must not arrive before the commit it names."""
        _run_in_worktree(shipping_ds, identical=False)

        reports = _fetch(shipping_ds)
        order = [r.dataset_path for r in reports
                 if r.result == WorktreeResult.FETCHED]

        assert order == ["derived", "."]


class TestFetchRefreshesMtimes:
    def test_identical_output_stops_looking_stale(self, shipping_ds: dict):
        """
        The case a diff-based refresh cannot see.

        A byte-identical result produces no commit, so the transport ships
        nothing and moves nothing -- yet the work was done and must not be
        repeated. Only copying mtimes out of the worktree fixes it.
        """
        _run_in_worktree(shipping_ds, identical=True)
        assert _looks_stale(shipping_ds["main"])

        reports = _fetch(shipping_ds)

        assert not _looks_stale(shipping_ds["main"])
        # nothing was merged, precisely because there was nothing to merge
        assert not [r for r in reports if r.result == WorktreeResult.FETCHED]
        assert [r.dataset_path for r in reports
                if r.result == WorktreeResult.SKIPPED_UP_TO_DATE] == ["derived", "."]

    def test_no_mtimes_leaves_it_stale(self, shipping_ds: dict):
        """Without the refresh the update is content-correct but still stale."""
        _run_in_worktree(shipping_ds, identical=True)

        reports = _fetch(shipping_ds, preserve_mtimes=False)

        assert _looks_stale(shipping_ds["main"])
        assert not [r for r in reports
                    if r.result == WorktreeResult.MTIMES_SYNCED]


class TestFetchCarriesSnakemakeRecords:
    @pytest.mark.requires_review
    def test_worktree_record_replaces_the_stale_one(
        self, shipping_ds: dict, snakemake_record
    ):
        """
        The reported case: the main checkout's own older record called a
        fetched, up-to-date output stale ("code has changed").

        Snakemake runs from the dataset holding the outputs, here `derived/`.
        """
        _run_in_worktree(shipping_ds, identical=False)
        key = "vis/ses-A"
        stale = snakemake_record(shipping_ds["main"] / "derived", key, "old rule")
        current = snakemake_record(shipping_ds["wt"] / "derived", key, "new rule")

        _fetch(shipping_ds)

        assert stale.read_text() == current.read_text()


class TestShippingIntoADirtyCheckout:
    """
    Unrelated work-in-progress must not block shipping.

    The workflow this exists for: create a worktree, start the long run, then
    keep developing in the main checkout. When the run finishes the main tree
    is dirty, but never in the paths the results occupy -- outputs go to the
    superdataset, code and inputs are only consumed.
    """

    def test_unrelated_dirty_file_neither_blocks_nor_is_touched(
        self, shipping_ds: dict,
    ):
        _run_in_worktree(shipping_ds, identical=False)
        _rewrite(shipping_ds["main"] / INPUT_FILE, b"work in progress")

        reports = _fetch(shipping_ds)

        assert not [r for r in reports if r.result == WorktreeResult.FAILED]
        assert (shipping_ds["main"] / OUTPUT_FILE).read_bytes() == \
            b"\x89PNG" + b"v2" * 50
        assert (shipping_ds["main"] / INPUT_FILE).read_bytes() == b"work in progress"


class TestCleanDivergenceIsMerged:
    """
    Divergence is routine, not a conflict.

    Recording a subdataset's new state in the superdataset is itself a
    superdataset commit, so as soon as work continues in the main checkout
    both sides have superdataset commits. When those commits moved *different*
    paths the merge is trivial, and `git merge-tree` says so before anything
    is touched.

    The merge must not depend on `git stash create`, which `git merge` runs
    before a real merge and which fails silently now and then under parallel
    jobs, killing the merge with "stash failed". Here it always fails.
    """

    def test_diverged_superdataset_is_merged_keeping_both_sides(
        self, shipping_ds: dict, tmp_path: Path, monkeypatch,
    ):
        real = _git(shipping_ds["main"], "--exec-path").stdout.strip()
        wrapper = tmp_path / "exec-path" / "git"
        wrapper.parent.mkdir()
        wrapper.write_text(
            '#!/bin/sh\n'
            '[ "$1 $2" = "stash create" ] && exit 1\n'
            f'GIT_EXEC_PATH={real} exec {real}/git "$@"\n'
        )
        wrapper.chmod(0o755)
        monkeypatch.setenv("GIT_EXEC_PATH", str(wrapper.parent))
        _run_in_worktree(shipping_ds, identical=False)
        main = shipping_ds["main"]
        (main / "notes.md").write_text("carried on working\n")
        Dataset(str(main)).save(
            message="unrelated superdataset work", result_renderer="disabled",
        )

        reports = _fetch(shipping_ds)

        assert not [r for r in reports if r.result == WorktreeResult.FAILED]
        how = {r.dataset_path: r.message
               for r in reports if r.result == WorktreeResult.FETCHED}
        assert "fast-forward" in how["derived"]
        assert "merge" in how["."]
        assert (main / OUTPUT_FILE).read_bytes() == b"\x89PNG" + b"v2" * 50
        assert (main / "notes.md").read_text() == "carried on working\n"
        assert not _looks_stale(main)
        assert len(_git(main, "log", "-1", "--format=%P").stdout.split()) == 2
        assert _git(main, "log", "-1", "--format=%s").stdout.startswith(
            "[DATALAD WORKTREE] Merge worktree branch")
        # what a superdataset merge can silently get wrong
        gitlink = _git(main, "rev-parse", "HEAD:derived").stdout.strip()
        assert gitlink == _head(main / "derived")
        assert _git(main, "status", "--porcelain").stdout == ""


class TestPreflightRefuses:
    def test_colliding_path_changes_nothing(self, shipping_ds: dict):
        _run_in_worktree(shipping_ds, identical=False)
        _rewrite(shipping_ds["main"] / OUTPUT_FILE, b"hand-edited, uncommitted")
        before = _head(shipping_ds["main"] / "derived")

        reports = _fetch(shipping_ds)

        assert [r.result for r in reports] == [WorktreeResult.FAILED]
        assert "would overwrite uncommitted changes" in reports[0].message
        assert "vis/ses-A/heatmaps/a.png" in reports[0].message
        assert _head(shipping_ds["main"] / "derived") == before
        assert (shipping_ds["main"] / OUTPUT_FILE).read_bytes() == \
            b"hand-edited, uncommitted"

    def test_conflicting_divergence_changes_nothing(self, shipping_ds: dict):
        """Both sides rewrote the same output: merge-tree reports a conflict."""
        _run_in_worktree(shipping_ds, identical=False)
        main_sub = shipping_ds["main"] / "derived"
        _rewrite(main_sub / "vis/ses-A/heatmaps/a.png", b"\x89PNG" + b"local" * 50)
        Dataset(str(main_sub)).save(message="local edit", result_renderer="disabled")
        before_super = _head(shipping_ds["main"])
        before_sub = _head(main_sub)

        reports = _fetch(shipping_ds)

        assert all(r.result == WorktreeResult.FAILED for r in reports)
        assert any("conflicts with" in r.message for r in reports)
        assert _head(shipping_ds["main"]) == before_super
        assert _head(main_sub) == before_sub


def _change_locally(path: Path, change: str) -> None:
    """Leave ``path`` with one kind of uncommitted change in its repository."""
    repo = path.parent
    while not (repo / ".git").exists():
        repo = repo.parent
    rel = str(path.relative_to(repo))
    if change == "deleted":
        # What Snakemake does to a stale output before rerunning its job.
        path.unlink()
    elif change == "staged deletion":
        _git(repo, "rm", "-q", rel)
    elif change == "modified":
        _rewrite(path, b"hand-edited, uncommitted")
    elif change == "unlocked":
        # A typechange: what `datalad run` does to an output before writing it.
        ds = Dataset(str(repo))
        ds.get(path=str(path), result_renderer="disabled")
        ds.unlock(path=str(path), result_renderer="disabled")


@pytest.mark.parametrize("where", ["subdataset, fast-forward", "superdataset, merge"])
@pytest.mark.parametrize(("change", "fetched"), [
    ("deleted", True),
    ("staged deletion", False),
    ("modified", False),
    ("unlocked", False),
])
def test_fetch_overwrites_a_local_change_exactly_when_git_would(
    shipping_ds: dict, where: str, change: str, fetched: bool,
):
    """
    Git overwrites an unstaged deletion of a tracked path, and refuses every
    other uncommitted change to a path the incoming commits touch. Fetch
    follows the same rule. A Snakemake rerun depends on this: Snakemake
    deletes a stale output in the main checkout before the job regenerates
    it in a worktree.
    """
    main, wt = shipping_ds["main"], shipping_ds["wt"]
    if where.startswith("subdataset"):
        target = OUTPUT_FILE
        _run_in_worktree(shipping_ds, identical=False)
    else:
        target = INPUT_FILE  # any tracked superdataset file the job rewrites
        _rewrite(wt / target, b"regenerated")
        Dataset(str(wt)).save(message="regenerate", result_renderer="disabled")
        (main / "notes.md").write_text("another job's result\n")
        Dataset(str(main)).save(message="diverge", result_renderer="disabled")
    repo = main / "derived" if target == OUTPUT_FILE else main
    before = _head(repo)
    _change_locally(main / target, change)
    status_before = _git(repo, "status", "--porcelain").stdout

    reports = _fetch(shipping_ds)

    failed = [r for r in reports if r.result == WorktreeResult.FAILED]
    if fetched:
        assert not failed
        assert (main / target).read_bytes() == (wt / target).read_bytes()
        assert _git(repo, "status", "--porcelain").stdout == ""
    else:
        assert failed
        assert all("would overwrite uncommitted changes" in r.message for r in failed)
        assert _head(repo) == before
        assert _git(repo, "status", "--porcelain").stdout == status_before


class TestFetchGuards:

    def test_dry_run_changes_nothing(self, shipping_ds: dict):
        _run_in_worktree(shipping_ds, identical=False)
        before = _head(shipping_ds["main"] / "derived")

        reports = _fetch(shipping_ds, dry_run=True)

        assert _head(shipping_ds["main"] / "derived") == before
        assert _looks_stale(shipping_ds["main"])
        assert [r.result for r in reports] == [
            WorktreeResult.SKIPPED_DRY_RUN, WorktreeResult.SKIPPED_DRY_RUN,
        ]
        assert "would fast-forward" in reports[0].message


class TestRefreshingAWorktree:
    """
    `fetch` with no argument, run inside a worktree.

    The other direction: bring the checkout you came from into this worktree,
    mtimes included. When the worktree is already up to date no commits move
    and it reduces to an mtime repair -- which is all the removed
    `sync-mtimes` subcommand ever did.
    """

    def test_brings_the_worktree_forward_when_behind(self, shipping_ds: dict):
        """Development continued in main while the worktree sat still."""
        main, wt = shipping_ds["main"], shipping_ds["wt"]
        (main / "notes.md").write_text("developed in main\n")
        Dataset(str(main)).save(message="dev", result_renderer="disabled")

        reports = list(fetch_nested_worktrees(main_path=wt, worktree_path=main))

        assert (wt / "notes.md").read_text() == "developed in main\n"
        assert [r.dataset_path for r in reports
                if r.result == WorktreeResult.FETCHED] == ["."]

    def test_cli_with_no_target_from_inside_the_worktree(
        self, shipping_ds: dict, capsys, monkeypatch,
    ):
        wt, main = shipping_ds["wt"], shipping_ds["main"]
        original = os.lstat(main / OUTPUT_FILE).st_mtime_ns
        _touch(wt / OUTPUT_FILE)
        monkeypatch.chdir(wt)

        exit_code = main_cli(["fetch"])

        assert exit_code == 0
        assert "mtimes" in capsys.readouterr().out
        assert os.lstat(wt / OUTPUT_FILE).st_mtime_ns == original

    def test_cli_with_no_target_in_a_main_checkout_fails(
        self, shipping_ds: dict, capsys, monkeypatch,
    ):
        monkeypatch.chdir(shipping_ds["main"])

        exit_code = main_cli(["fetch"])

        assert exit_code == 1
        assert "not a linked worktree" in capsys.readouterr().err


class TestFetchCLI:

    def test_main_updates_by_branch_name(self, shipping_ds: dict, monkeypatch):
        _run_in_worktree(shipping_ds, identical=False)
        monkeypatch.chdir(shipping_ds["main"])

        exit_code = main_cli(["fetch", "runs"])

        assert exit_code == 0
        assert _head(shipping_ds["main"]) == _head(shipping_ds["wt"])
        assert not _looks_stale(shipping_ds["main"])


def test_a_removed_worktree_does_not_resolve(shipping_ds: dict):
    """A directory removed with rm -rf lingers in git's records until pruned."""
    shutil.rmtree(shipping_ds["wt"])

    with pytest.raises(ValueError, match="no worktree on branch 'runs'"):
        resolve_fetch_source("runs", shipping_ds["main"])
