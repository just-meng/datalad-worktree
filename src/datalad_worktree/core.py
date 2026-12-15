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
    STARTING = auto()              # about to create/delete; the message names the step
    CREATED = auto()
    SKIPPED_NOT_INSTALLED = auto()
    SKIPPED_NOT_GIT_REPO = auto()
    SKIPPED_DRY_RUN = auto()
    SKIPPED_NO_WORKTREE = auto()   # delete: no worktree found at path/branch
    SKIPPED_IN_USE = auto()        # delete --exec: the worktree's job is running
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
    WorktreeResult.SKIPPED_IN_USE,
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


def commits_ahead(repo_path: Path, branch: str) -> int | None:
    """How many commits ``branch`` holds that ``HEAD`` does not; None if git cannot say."""
    result = git(repo_path, "rev-list", "--count", f"HEAD..{branch}")
    return int(result.stdout) if result.returncode == 0 else None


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

    # One block per worktree, blank-line separated, of "<key> <value>" lines;
    # "bare" and "detached" have no value.
    entries: list[GitWorktreeEntry] = []
    for block in result.stdout.split("\n\n"):
        fields = {key: value for key, _, value in
                  (line.partition(" ") for line in block.splitlines())}
        if "worktree" not in fields:
            continue
        branch = fields.get("branch")
        entries.append(GitWorktreeEntry(
            path=Path(fields["worktree"]),
            commit=fields.get("HEAD", ""),
            branch=branch.removeprefix("refs/heads/") if branch else None,
            bare="bare" in fields,
        ))
    return entries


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


# ── What add may replace and delete may delete ───────────────────────────────
#
# Only a worktree of the dataset the command runs in, and only when it isn't
# part of a superdataset's worktree. Everything else is refused, -f or not
# (-f only discards unmerged commits), with one of these messages, which name
# the ground: the path, or the branch.


def enclosing_worktree(path: Path) -> tuple[Path, Path] | None:
    """
    The superdataset worktree that ``path`` is part of, and its main checkout.

    Walks up from ``path`` while each step is a subdataset of the repository
    above it (a gitlink in its index), so a directory that merely sits inside
    a worktree doesn't count. The outermost linked worktree on the way is
    returned, since it is the one the user made. A linked worktree's git dir
    differs from its common dir; that tells it from a subdataset checkout,
    whose .git is a file as well. None if ``path`` is part of no worktree.
    """
    path = path.resolve()
    outermost = None
    while path.parent != path and (top := toplevel(path.parent)) is not None:
        stage = git(top, "ls-files", "--stage", "--",
                    str(path.relative_to(top))).stdout.split()
        if stage[:1] != ["160000"]:
            break
        dirs = git(top, "rev-parse", "--path-format=absolute",
                   "--git-dir", "--git-common-dir").stdout.split()
        if len(dirs) == 2 and dirs[0] != dirs[1]:
            outermost = top
        path = top
    if outermost is None:
        return None
    return outermost, git_worktree_list(outermost)[0].path


def path_refusal(dataset: Path, path: Path) -> str | None:
    """
    Why the worktree at ``path`` may not be replaced or deleted from
    ``dataset``, or None if it may (or nothing is there).
    """
    path = path.resolve()
    entries = git_worktree_list(dataset)
    if path == entries[0].path.resolve():
        return f"{path} is this dataset's main checkout"
    if not path.exists():
        return None
    if path not in {e.path.resolve() for e in entries[1:]}:
        return f"{path} is not a worktree of this dataset"
    enclosing = enclosing_worktree(path)
    if enclosing is not None:
        worktree, superdataset = enclosing
        return (f"{path} is part of {worktree}, "
                f"a worktree of the superdataset {superdataset}")
    return None


def branch_refusal(branch: str, at: Path) -> str:
    """Why ``branch``, checked out at ``at``, can't be used or deleted here."""
    enclosing = enclosing_worktree(at)
    if enclosing is None:
        return f"branch '{branch}' is checked out at {at.resolve()}"
    worktree, superdataset = enclosing
    return (f"branch '{branch}' is checked out in {worktree}, "
            f"a worktree of the superdataset {superdataset}")
