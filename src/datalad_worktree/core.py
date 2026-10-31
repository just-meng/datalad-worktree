"""
Shared types, validation, and git helpers for datalad-worktree.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path

logger = logging.getLogger(__name__)


# ── Result types ─────────────────────────────────────────────────────────────


class WorktreeResult(Enum):
    """Outcome of a single worktree operation."""
    STARTING = auto()              # about to create/delete (progress indicator)
    CREATED = auto()
    SKIPPED_NOT_INSTALLED = auto()
    SKIPPED_NOT_GIT_REPO = auto()
    SKIPPED_DRY_RUN = auto()
    SKIPPED_NO_WORKTREE = auto()   # delete: no worktree found at path/branch
    SKIPPED_CONTAINER = auto()     # add: container left unconfigured (see message)
    SKIPPED_UP_TO_DATE = auto()    # fetch: nothing in the worktree to bring in
    CONFIGURED = auto()            # add: container bind-mount config written
    MTIMES_SYNCED = auto()         # add: mtimes copied from the source working tree
    ANNEX_REPAIRED = auto()        # add: ran git-annex's post-checkout hook in its place
    FETCHED = auto()               # fetch: a worktree's commits brought in
    DELETED = auto()
    DELETED_BRANCH = auto()
    FAILED = auto()


SKIPPED_RESULTS = frozenset({
    WorktreeResult.SKIPPED_NOT_INSTALLED,
    WorktreeResult.SKIPPED_NOT_GIT_REPO,
    WorktreeResult.SKIPPED_DRY_RUN,
    WorktreeResult.SKIPPED_NO_WORKTREE,
    WorktreeResult.SKIPPED_CONTAINER,
    WorktreeResult.SKIPPED_UP_TO_DATE,
})


@dataclass
class WorktreeReport:
    """Report for a single worktree operation."""
    dataset_path: str  # relative path (or "." for superds)
    source: Path
    destination: Path
    result: WorktreeResult
    branch: str
    message: str = ""


# ── Git ──────────────────────────────────────────────────────────────────────


def git(repo_path: Path, *args: str) -> subprocess.CompletedProcess:
    """Run a git command in ``repo_path``, capturing its output as text."""
    return subprocess.run(
        ["git", "-C", str(repo_path), *args], capture_output=True, text=True,
    )


def toplevel(path: Path) -> Path | None:
    """The root of the working tree containing ``path``, or None."""
    result = git(path, "rev-parse", "--show-toplevel")
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None


def is_git_repo(path: Path) -> bool:
    """Check if a path is a valid git repository."""
    return git(path, "rev-parse", "--git-dir").returncode == 0


def is_git_repo_root(path: Path) -> bool:
    """
    Check whether a path is the *root* of a working tree.

    ``is_git_repo`` only asks whether git can find a repository from here,
    and git walks up -- so it answers True for an empty submodule mount
    point, reporting the enclosing superdataset. Anything that resolves one
    dataset against another needs this stricter question.
    """
    return toplevel(path) == path.resolve()


# ── Validation ───────────────────────────────────────────────────────────────


def validate_superds(path: Path) -> Path:
    """
    Validate that the given path is the root of a git repository.

    Returns the resolved absolute path.

    Raises
    ------
    ValueError
        If the path is not a git repo root.
    """
    path = path.resolve()
    root = toplevel(path)
    if root is None:
        raise ValueError(f"Not a git repository: {path}")
    if root != path:
        raise ValueError(
            f"Not at repository root.\n"
            f"  Given path: {path}\n"
            f"  Repo root:  {root}"
        )

    return path


# ── Branches and worktrees ───────────────────────────────────────────────────


def git_branch_exists(repo_path: Path, branch: str) -> bool:
    """Check whether a branch exists in the given repository."""
    return git(repo_path, "rev-parse", "--verify", branch).returncode == 0


def git_current_branch(repo_path: Path) -> str:
    """The branch checked out in ``repo_path``, or "" if detached."""
    result = git(repo_path, "symbolic-ref", "--short", "-q", "HEAD")
    return result.stdout.strip() if result.returncode == 0 else ""


@dataclass
class GitWorktreeEntry:
    """A single entry from `git worktree list --porcelain`."""
    path: Path
    commit: str
    branch: str | None  # None if detached HEAD
    bare: bool = False


def git_worktree_list(repo_path: Path) -> list[GitWorktreeEntry]:
    """Parse `git worktree list --porcelain` for a repository."""
    result = git(repo_path, "worktree", "list", "--porcelain")
    if result.returncode != 0:
        return []

    entries: list[GitWorktreeEntry] = []
    current: dict = {}

    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            if current:
                entries.append(_parse_worktree_entry(current))
            current = {"path": line[len("worktree "):]}
        elif line.startswith("HEAD "):
            current["commit"] = line[len("HEAD "):]
        elif line.startswith("branch "):
            # "branch refs/heads/main" -> "main"
            ref = line[len("branch "):]
            if ref.startswith("refs/heads/"):
                current["branch"] = ref[len("refs/heads/"):]
            else:
                current["branch"] = ref
        elif line == "bare":
            current["bare"] = True
        elif line == "detached":
            current["detached"] = True

    if current:
        entries.append(_parse_worktree_entry(current))

    return entries


def _parse_worktree_entry(data: dict) -> GitWorktreeEntry:
    return GitWorktreeEntry(
        path=Path(data["path"]),
        commit=data.get("commit", ""),
        branch=data.get("branch"),
        bare=data.get("bare", False),
    )


def git_worktree_prune(repo_path: Path) -> None:
    """
    Run `git worktree prune` to drop administrative data for worktrees
    whose directory is gone (e.g. removed with `rm -rf` instead of
    `worktree delete`).
    """
    git(repo_path, "worktree", "prune")


def git_branch_checked_out_at(repo_path: Path, branch: str) -> Path | None:
    """
    If ``branch`` is checked out in any worktree of ``repo_path``,
    return that worktree's path. Otherwise return None.
    """
    for entry in git_worktree_list(repo_path):
        if entry.branch == branch and not entry.bare:
            return entry.path
    return None
