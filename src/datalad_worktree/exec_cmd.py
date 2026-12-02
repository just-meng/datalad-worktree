"""
Run one command in a throwaway nested worktree and bring its commits home.

Several `datalad run` jobs can't run at once in a single checkout. Two
commits collide on the index lock, and `datalad run` mistakes another job's
commit for one its own command made, because HEAD moved while it ran. In a
worktree of its own, each job has its own index and HEAD. Only the steps
that touch the shared checkout, which are creating the worktree, fetching
and deleting, are serialized, by a lock in the git dir. The command itself
runs in parallel. git-annex is safe to share: it detects concurrent commits
to its branch and recovers ("recovery from race" in that branch's log).

Snakemake uses this through snakemake-executor-plugin-worktree, which runs
each job's own Snakemake process here. Snakemake then deletes stale outputs
in the job's worktree, not in the main checkout.
"""

from __future__ import annotations

import fcntl
import logging
import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from datalad_worktree.add import create_nested_worktrees
from datalad_worktree.core import WorktreeReport, WorktreeResult, git
from datalad_worktree.delete import delete_nested_worktrees
from datalad_worktree.fetch import fetch_nested_worktrees

logger = logging.getLogger(__name__)


@contextmanager
def _locked(git_dir: Path) -> Iterator[None]:
    with open(git_dir / "worktree-exec.lock", "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def exec_in_worktree(
    superds: Path,
    command: list[str],
    on_report: Callable[[WorktreeReport], None],
) -> int:
    """
    Run ``command`` at the root of a new worktree of ``superds``, then fetch
    its commits and delete the worktree.

    The worktree is checked out from HEAD: the command never sees
    uncommitted changes, which its run record wouldn't describe. It lives in
    the git dir, so it shares a filesystem with the annex and stays out of
    ``git status``. If the command fails, or its commits can't be fetched,
    the worktree is kept for inspection.

    Returns the command's exit code, or 1 when a worktree step failed.
    """
    common_dir = git(superds, "rev-parse", "--path-format=absolute",
                     "--git-common-dir")
    common_dir.check_returncode()
    git_dir = Path(common_dir.stdout.strip())
    branch = f"exec-{uuid.uuid4().hex[:8]}"
    worktree = git_dir / "worktree-exec" / branch

    def succeeded(reports: Iterator[WorktreeReport]) -> bool:
        ok = True
        for report in reports:
            on_report(report)
            ok &= report.result != WorktreeResult.FAILED
        return ok

    with _locked(git_dir):
        if not succeeded(create_nested_worktrees(superds, worktree, branch)):
            return 1

    code = subprocess.run(command, cwd=worktree).returncode
    if code == 0:
        with _locked(git_dir):
            if succeeded(fetch_nested_worktrees(superds, worktree)):
                return 0 if succeeded(delete_nested_worktrees(superds, str(worktree))) else 1
        code = 1
    logger.warning("worktree kept for inspection: %s", worktree)
    return code
