"""Tests for `worktree exec`: run one command in a throwaway worktree."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from datalad.distribution.dataset import Dataset

from datalad_worktree.cli import main as main_cli


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
    ).stdout


def _exec_worktrees(superds: Path) -> list[Path]:
    """Worktrees of the superdataset other than its main checkout."""
    paths = [
        Path(line.split(" ", 1)[1])
        for line in _git(superds, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    ]
    return paths[1:]


def _run(script: str) -> list[str]:
    return ["datalad", "run", "--explicit", "-o", "out.dat", script]


@pytest.mark.parametrize(("case", "script", "exit_code", "content", "kept"), [
    ("first run", "echo new > out.dat", 0, "new\n", False),
    ("rerun", "echo new > out.dat", 0, "new\n", False),
    ("rerun, command fails", "exit 3", 3, "old\n", True),
    ("rerun, fetch refused by a local edit",
     "echo new > out.dat", 1, "local edit\n", True),
])
def test_exec_outcome(
    superds: dict, case: str, script: str, exit_code: int,
    content: str, kept: bool,
):
    """
    A successful command's commits arrive in the main checkout and its
    worktree is deleted. Otherwise the main checkout is untouched and the
    worktree is kept, inside the git dir. The exit code is the command's
    own, which datalad run passes through, or 1 if its results couldn't be
    fetched.
    """
    main = superds["super"]
    if case.startswith("rerun"):
        (main / "out.dat").write_text("old\n")
        Dataset(str(main)).save(message="old output", result_renderer="disabled")
    if "local edit" in case:
        (main / "out.dat").unlink()
        (main / "out.dat").write_text("local edit\n")
    head_before = _git(main, "rev-parse", "HEAD")

    rc = main_cli(["exec", "-d", str(main), "--", *_run(script)])

    assert rc == exit_code
    assert (main / "out.dat").read_text() == content
    left = _exec_worktrees(main)
    if kept:
        assert _git(main, "rev-parse", "HEAD") == head_before
        common = Path(_git(main, "rev-parse", "--path-format=absolute",
                           "--git-common-dir").strip())
        assert len(left) == 1 and left[0].is_relative_to(common)
    else:
        assert _git(main, "status", "--porcelain") == ""
        assert left == []


def test_parallel_jobs_all_arrive(superds: dict):
    """
    The reason the command exists. Several `datalad run` jobs in one
    checkout race on its index and HEAD. Started through `worktree exec`
    at the same time, each in its own nested worktree, they all succeed
    and all their commits arrive.
    """
    main = superds["super"]
    n = 4
    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "datalad_worktree", "exec", "--",
             "datalad", "run", "--explicit", "-m", f"job {i}", "-o", f"out{i}.dat",
             f"sleep 2; echo {i} > out{i}.dat"],
            cwd=main, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        for i in range(n)
    ]
    outputs = [p.communicate()[0] for p in procs]

    assert [p.returncode for p in procs] == [0] * n, "\n".join(outputs)
    for i in range(n):
        assert (main / f"out{i}.dat").read_text() == f"{i}\n"
    log = _git(main, "log", "--format=%s")
    assert sum(line.startswith("[DATALAD RUNCMD] job") for line in log.splitlines()) == n
    assert _git(main, "status", "--porcelain") == ""
    assert _exec_worktrees(main) == []


@pytest.mark.parametrize("front_end", ["cli", "datalad"])
def test_no_command_is_an_error(superds: dict, front_end: str):
    main = superds["super"]
    if front_end == "cli":
        assert main_cli(["exec", "-d", str(main)]) == 1
    else:
        from datalad_worktree.dl_command import WorktreeExec

        results = list(WorktreeExec.__call__(
            dataset=str(main), on_failure="ignore", result_renderer="disabled",
        ))
        assert [r["status"] for r in results] == ["error"]
    assert _exec_worktrees(main) == []
