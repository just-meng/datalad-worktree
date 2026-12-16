"""Tests for `worktree exec`: run one command in a throwaway worktree."""

from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import sys
import time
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


def _kept(superds: Path) -> list[Path]:
    """Worktrees exec kept for inspection: marked, and out of the pool."""
    return [p for p in _exec_worktrees(superds)
            if p.with_name(f"{p.name}.failed").exists()]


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
    worktree returns to the pool. Otherwise the main checkout is untouched
    and the worktree is kept, inside the git dir, out of the pool. The exit code is the command's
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
    left = _kept(main)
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
    assert _kept(main) == []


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


@pytest.mark.parametrize("to_group", [True, False], ids=["group", "process"])
@pytest.mark.parametrize("committed", [False, True], ids=["nothing", "committed"])
def test_terminated_job_returns_its_worktree(
    superds: dict, tmp_path: Path, to_group: bool, committed: bool,
):
    """
    Snakemake cancels a job, on Ctrl-C for one, with SIGTERM to its process
    group. The worktree returns to the pool then, unless the command had
    committed something, which the next job's reset would discard. A SIGTERM sent to exec
    alone is passed on to the command, which would otherwise run on.
    """
    main = superds["super"]
    head_before = _git(main, "rev-parse", "HEAD")
    started = tmp_path / "started"
    commit = "git commit -q --allow-empty -m partial; " if committed else ""
    proc = subprocess.Popen(
        [sys.executable, "-m", "datalad_worktree", "exec", "--",
         "sh", "-c", f"{commit}touch {started}; exec sleep 60"],
        cwd=main, start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    for _ in range(600):
        if started.exists() or proc.poll() is not None:
            break
        time.sleep(0.1)
    assert started.exists(), proc.communicate()[0]

    if to_group:
        os.killpg(proc.pid, signal.SIGTERM)
    else:
        proc.send_signal(signal.SIGTERM)
    output = proc.communicate(timeout=30)[0]

    assert proc.returncode == 128 + signal.SIGTERM, output
    assert len(_kept(main)) == committed, output
    assert _git(main, "rev-parse", "HEAD") == head_before


@pytest.mark.parametrize("force", [False, True], ids=["plain", "force"])
def test_delete_exec_deletes_what_exec_left_behind(
    superds: dict, tmp_path: Path, force: bool,
):
    """
    `delete --exec` deletes the worktrees of failed or killed jobs, leaves a
    running job's alone, and, like `delete`, deletes one whose job committed
    something only with -f. Worktrees not made by exec aren't its business.
    Locks and marks whose worktree is gone go too, unless a job holds the lock.
    """
    main = superds["super"]
    assert main_cli(["exec", "-d", str(main), "--", "sh", "-c", "exit 3"]) == 3
    assert main_cli(["exec", "-d", str(main), "--", "sh", "-c",
                     "git commit -q --allow-empty -m partial; exit 3"]) == 3
    committed, failed = sorted(
        _exec_worktrees(main),
        key=lambda p: _git(p, "log", "-1", "--format=%s") != "partial\n")
    other = superds["wt_location"] / "other"
    assert main_cli(["add", "-d", str(main), "other", str(other)]) == 0
    started = tmp_path / "started"
    running = subprocess.Popen(
        [sys.executable, "-m", "datalad_worktree", "exec", "--",
         "sh", "-c", f"touch {started}; exec sleep 60"],
        cwd=main, start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(600):
            if started.exists():
                break
            time.sleep(0.1)
        busy = next(p for p in _exec_worktrees(main)
                    if p not in (failed, committed, other))

        exec_dir = failed.parent
        orphans = [exec_dir / "pool-90.lock", exec_dir / "pool-91.failed"]
        for orphan in orphans:
            orphan.touch()
        held = open(exec_dir / "pool-92.lock", "a")
        fcntl.flock(held, fcntl.LOCK_EX)

        rc = main_cli(["delete", "--exec", "-d", str(main)] + ["-f"] * force)

        held.close()
        assert not any(o.exists() for o in orphans)
        assert (exec_dir / "pool-92.lock").exists()
        assert busy.with_name(f"{busy.name}.lock").exists()

        assert running.poll() is None
        kept = [committed, other, busy] if not force else [other, busy]
        assert sorted(_exec_worktrees(main)) == sorted(kept)
        assert rc == (0 if force else 1)
        assert not failed.with_name(f"{failed.name}.lock").exists()
    finally:
        os.killpg(running.pid, signal.SIGTERM)
        running.wait()


def test_fetch_refreshes_only_what_the_job_wrote(superds: dict):
    """
    A job that rewrites an output byte-identically makes no commit, so only
    the mtime it copies back makes the output look fresh in the main
    checkout. A file the job didn't touch keeps its mtime there: the job's
    worktree is checked out without mtimes, so copying everything back
    would make every file look new.
    """
    main = superds["super"]
    for name in ("out.dat", "other.dat"):
        (main / name).write_text("same\n")
    Dataset(str(main)).save(message="outputs", to_git=True, result_renderer="disabled")
    old = 1_000_000_000
    for name in ("out.dat", "other.dat"):
        os.utime(main / name, (old, old))

    rc = main_cli(["exec", "-d", str(main), "--", "sh", "-c", "sleep 0.1; echo same > out.dat"])

    assert rc == 0
    assert os.stat(main / "out.dat").st_mtime > old
    assert os.stat(main / "other.dat").st_mtime == old


def test_a_pooled_worktree_starts_clean(superds: dict):
    """
    The next job reuses the worktree, reset to HEAD: the previous job's
    untracked files are gone, while ignored ones, a uv environment for one,
    stay for it.
    """
    main = superds["super"]
    (main / ".gitignore").write_text(".venv/\n")
    Dataset(str(main)).save(message="ignore", to_git=True, result_renderer="disabled")
    leave = "mkdir .venv; touch .venv/env leftover; pwd > ../where"

    assert main_cli(["exec", "-d", str(main), "--", "sh", "-c", leave]) == 0
    check = "ls -A .venv leftover > ../seen 2>&1; pwd >> ../seen; true"
    assert main_cli(["exec", "-d", str(main), "--", "sh", "-c", check]) == 0

    pool = Path(_git(main, "rev-parse", "--path-format=absolute",
                     "--git-common-dir").strip()) / "worktree-exec"
    first = (pool / "where").read_text()
    seen = (pool / "seen").read_text().splitlines()
    assert "env" in seen and seen[-1] == first.strip()
    assert any("leftover" in line and "No such file" in line for line in seen)
