"""
Run one command in a nested worktree of its own and bring its commits home.

Several `datalad run` jobs can't run at once in a single checkout. Two
commits collide on the index lock, and `datalad run` mistakes another job's
commit for one its own command made, because HEAD moved while it ran. In a
worktree of its own, each job has its own index and HEAD. Only the steps
that touch the shared checkout, which are preparing the worktree and
fetching, are serialized, by a lock in the git dir. The command itself runs
in parallel.

The worktrees are a pool, reused from job to job: ``pool-<n>`` in
``<git-dir>/worktree-exec/``. Checking out a fresh worktree for every job
was what limited a run: ``git worktree add`` of a 41k-file hierarchy took
0.4 s on an idle machine and 0.8 s on average under 16 jobs, and it ran
under the lock, so 64 jobs of 8 s each spent 153 s of a 250 s run queuing
for it. Resetting a pooled worktree to HEAD rewrites only the files that
changed since its last job. git-annex is safe to share: it detects concurrent commits
to its branch and recovers ("recovery from race" in that branch's log).

Snakemake uses this through snakemake-executor-plugin-worktree, which runs
each job's own Snakemake process here. Snakemake then deletes stale outputs
in the job's worktree, not in the main checkout.
"""

from __future__ import annotations

import fcntl
import logging
import os
import signal
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path

from datalad_worktree.add import create_nested_worktrees
from datalad_worktree.core import (
    WorktreeReport,
    WorktreeResult,
    git,
    git_worktree_list,
    is_git_repo_root,
)
from datalad_worktree.delete import delete_nested_worktrees
from datalad_worktree.discovery import dataset_repos
from datalad_worktree.fetch import fetch_nested_worktrees

logger = logging.getLogger(__name__)


@contextmanager
def _locked(lock: Path, wait: bool = True) -> Iterator[bool]:
    """Hold ``lock``; without ``wait``, yield False if someone else holds it."""
    with open(lock, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def _shared_lock(git_dir: Path) -> Path:
    """Serializes the steps that touch the shared checkout."""
    return git_dir / "worktree-exec.lock"


def _job_lock(worktree: Path) -> Path:
    """
    Held by a job for as long as it runs, so delete_exec_worktrees leaves its
    worktree alone. The kernel releases it however the job ends.
    """
    return worktree.with_name(f"{worktree.name}.lock")


def _failed_mark(worktree: Path) -> Path:
    """Marks a pooled worktree kept for inspection, so no job reuses it."""
    return worktree.with_name(f"{worktree.name}.failed")


def _git_dir(superds: Path) -> Path:
    common_dir = git(superds, "rev-parse", "--path-format=absolute",
                     "--git-common-dir")
    common_dir.check_returncode()
    return Path(common_dir.stdout.strip())


def _run(command: list[str], cwd: Path) -> tuple[int, bool]:
    """
    Run ``command`` in ``cwd``: its exit code, and whether we were sent
    SIGTERM while it ran.

    SIGTERM is passed on to the command and waited out, so the worktree is
    only deleted once nothing runs in it. Snakemake signals the whole
    process group, so the command has it already; a SIGTERM sent to this
    process alone reaches it this way.
    """
    terminated = False
    process = subprocess.Popen(command, cwd=cwd)

    def pass_on(signum, frame):
        nonlocal terminated
        terminated = True
        process.send_signal(signum)

    previous = signal.signal(signal.SIGTERM, pass_on)
    try:
        process.wait()
    finally:
        signal.signal(signal.SIGTERM, previous)
    return (128 + signal.SIGTERM if terminated else process.returncode), terminated


def exec_in_worktree(
    superds: Path,
    command: list[str],
    on_report: Callable[[WorktreeReport], None],
) -> int:
    """
    Run ``command`` at the root of a pooled worktree of ``superds``, set to
    HEAD, then fetch its commits.

    The command never sees uncommitted changes, which its run record
    wouldn't describe. The worktree lives in the git dir, so it shares a
    filesystem with the annex and stays out of ``git status``. If the
    command fails, or its commits can't be fetched, the worktree is kept for
    inspection and leaves the pool. Sent SIGTERM, we stop the command and
    return the worktree to the pool, unless the command committed something.

    Returns the command's exit code, 143 when terminated, or 1 when a
    worktree step failed.
    """
    git_dir = _git_dir(superds)
    pool = git_dir / "worktree-exec"
    pool.mkdir(exist_ok=True)
    n = 0
    while True:
        worktree = pool / f"pool-{n}"
        with _locked(_job_lock(worktree), wait=False) as free:
            if free and not _failed_mark(worktree).exists():
                return _job(superds, _shared_lock(git_dir), worktree, command,
                            on_report)
        n += 1


def _prepare(superds: Path, worktree: Path) -> Iterator[WorktreeReport]:
    """
    Set ``worktree`` to what each dataset of ``superds`` has checked out,
    creating it if it isn't a whole pooled worktree yet.

    Reset and cleaned, so nothing of the previous job remains but ignored
    files, such as a uv environment. Without mtimes: the job's Snakemake is
    forced to run its one job, so nothing in the worktree needs them, and
    everything newer than the job's start is then what the job wrote, which
    is all that fetch copies back.
    """
    datasets = dataset_repos(superds)
    if not all(is_git_repo_root(worktree / path) for path, _ in datasets):
        if worktree.exists():
            yield from delete_nested_worktrees(superds, str(worktree), force=True)
        # Its branch is the pool's own; a slot kept for inspection is never
        # recreated, so whatever the branch still holds may go.
        yield from create_nested_worktrees(superds, worktree, worktree.name,
                                           discard_unmerged=True,
                                           preserve_mtimes=False)
        return
    for path, repo in datasets:
        head = git(repo, "rev-parse", "HEAD").stdout.strip()
        for args in (("reset", "-q", "--hard", head), ("clean", "-q", "-fd")):
            result = git(worktree / path, *args)
            if result.returncode != 0:
                yield WorktreeReport(
                    dataset_path=path, source=repo, destination=worktree / path,
                    result=WorktreeResult.FAILED, branch=worktree.name,
                    message=f"git {args[0]} failed: {result.stderr.strip()}",
                )
                return


def _job(
    superds: Path, shared_lock: Path, worktree: Path, command: list[str],
    on_report: Callable[[WorktreeReport], None],
) -> int:
    def succeeded(reports: Iterator[WorktreeReport]) -> bool:
        ok = True
        for report in reports:
            on_report(report)
            ok &= report.result != WorktreeResult.FAILED
        return ok

    with _locked(shared_lock):
        if not succeeded(_prepare(superds, worktree)):
            _failed_mark(worktree).touch()
            return 1
    # Read from the filesystem's clock, the one the job's writes are stamped
    # by: it runs a few ms behind time.time_ns().
    os.utime(_job_lock(worktree))
    created = os.stat(_job_lock(worktree)).st_mtime_ns

    code, terminated = _run(command, worktree)
    if terminated:
        # Snakemake cancels a job, on Ctrl-C for one, with SIGTERM. The
        # command's partial outputs are worthless, so the next job's reset
        # may discard them, but not commits the command made.
        if not _own_commits(superds, worktree):
            return code
    elif code == 0:
        with _locked(shared_lock):
            if succeeded(fetch_nested_worktrees(superds, worktree,
                                                changed_since=created)):
                return 0
        code = 1
    _failed_mark(worktree).touch()
    logger.warning("worktree kept for inspection: %s", worktree)
    return code


def _own_commits(superds: Path, worktree: Path) -> bool:
    """Whether any dataset of ``worktree`` has commits its main checkout lacks."""
    return any(
        git(worktree / path, "rev-list", "--count",
            git(repo, "rev-parse", "HEAD").stdout.strip() + "..HEAD").stdout.strip()
        not in ("", "0")
        for path, repo in dataset_repos(superds)
        if is_git_repo_root(worktree / path)
    )


def delete_exec_worktrees(
    superds: Path, delete_branch: bool = True, force: bool = False,
    dry_run: bool = False,
) -> Iterator[WorktreeReport]:
    """
    Delete the worktrees ``exec`` left behind in ``superds``: its pool, and
    the worktrees of failed jobs kept for inspection.

    A running job's worktree is skipped. Each is deleted as ``delete <path>``
    deletes it, so one whose job committed something the main checkout
    lacks is refused unless ``force``.
    """
    git_dir = _git_dir(superds)
    exec_dir = (git_dir / "worktree-exec").resolve()
    # No job creates, fetches or deletes a worktree meanwhile.
    with _locked(_shared_lock(git_dir)):
        for entry in git_worktree_list(superds):
            if entry.path.resolve().parent != exec_dir:
                continue
            with _locked(_job_lock(entry.path), wait=False) as free:
                if not free:
                    yield WorktreeReport(
                        dataset_path=".", source=superds, destination=entry.path,
                        result=WorktreeResult.SKIPPED_IN_USE,
                        branch=entry.branch or "", message="its job is running",
                    )
                    continue
                yield from delete_nested_worktrees(
                    superds, str(entry.path), delete_branch, force, dry_run,
                )
            if not entry.path.exists():
                _job_lock(entry.path).unlink(missing_ok=True)
                _failed_mark(entry.path).unlink(missing_ok=True)
        # Locks and marks whose worktree is gone: a slot claimed but never
        # made, or a worktree deleted some other way. A held lock is a job
        # making its slot, which can only start once we let go.
        for stale in sorted([*exec_dir.glob("*.lock"), *exec_dir.glob("*.failed")]):
            if stale.with_suffix("").exists() or dry_run:
                continue
            with _locked(stale, wait=False) if stale.suffix == ".lock" else nullcontext(True) as free:
                if free:
                    stale.unlink(missing_ok=True)
