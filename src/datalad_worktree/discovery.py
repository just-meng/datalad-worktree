"""
Subdataset discovery via recursive .gitmodules parsing.
"""

from __future__ import annotations

import configparser
import logging
from dataclasses import dataclass
from pathlib import Path

from datalad_worktree.core import git, is_git_repo, is_git_repo_root

logger = logging.getLogger(__name__)


@dataclass
class SubDataset:
    """A subdataset as the working tree has it."""

    # Path relative to the superdataset root
    rel_path: str
    # Absolute path to the subdataset
    abs_path: Path
    # Whether the subdataset is actually installed (has .git)
    installed: bool = True


def _submodule_paths(text: str, source: object) -> list[str]:
    """The submodule paths a ``.gitmodules`` file registers, given its text."""
    config = configparser.ConfigParser()
    try:
        config.read_string(text)
    except configparser.Error as exc:
        logger.warning("could not parse .gitmodules in %s: %s", source, exc)
        return []
    return [
        config.get(section, "path") for section in config.sections()
        if section.startswith('submodule "') and config.has_option(section, "path")
    ]


def discover_subdatasets(superds_path: Path, _prefix: str = "") -> list[SubDataset]:
    """
    Every subdataset under ``superds_path``, parents before children.

    Read from the ``.gitmodules`` files in the working tree, descending
    into each installed subdataset.
    """
    gitmodules = superds_path / ".gitmodules"
    if not gitmodules.is_file():
        return []

    found: list[SubDataset] = []
    for path in _submodule_paths(gitmodules.read_text(), gitmodules):
        sub = SubDataset(
            rel_path=f"{_prefix}/{path}" if _prefix else path,
            abs_path=superds_path / path,
            installed=(superds_path / path / ".git").exists(),
        )
        found.append(sub)
        if sub.installed:
            found += discover_subdatasets(sub.abs_path, _prefix=sub.rel_path)
    return found


def dataset_repos(superds_path: Path) -> list[tuple[str, Path]]:
    """``(dataset_path, repo)`` for the superdataset and each installed subdataset."""
    return [(".", superds_path)] + [
        (s.rel_path, s.abs_path) for s in discover_subdatasets(superds_path)
        if s.installed and is_git_repo(s.abs_path)
    ]


# ── Discovery from a commit, rather than from the working tree ────────────────


@dataclass
class RecordedDataset:
    """A dataset as some *commit* records it, not as the checkout has it."""

    # Path relative to the superdataset root
    rel_path: str
    # Where its repository sits in the main checkout
    abs_path: Path
    # The commit its parent dataset records for it
    commit: str
    # rel_path of the dataset that registers it; "." is the superdataset
    parent: str
    # Whether a repository is actually present at abs_path, i.e. whether a
    # worktree can be made of it at all
    available: bool


def _gitmodules_at(repo_path: Path, commit: str) -> list[str]:
    """Submodule paths registered in ``.gitmodules`` at ``commit``."""
    result = git(repo_path, "show", f"{commit}:.gitmodules")
    if result.returncode != 0:
        return []  # no .gitmodules at that commit
    return _submodule_paths(result.stdout, f"{repo_path} at {commit}")


def gitlink_at(repo_path: Path, commit: str, path: str) -> str | None:
    """
    The commit a dataset records for the subdataset at ``path``.

    ``<commit>:<path>`` resolves the gitlink -- a tree entry of mode 160000
    whose hash is a commit in the *other* repository. Returns None when the
    path is not registered at that commit.
    """
    result = git(repo_path, "rev-parse", f"{commit}:{path}")
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def recorded_hierarchy(
    superds_path: Path,
    commit: str,
    _rel_prefix: str = "",
) -> list[RecordedDataset]:
    """
    The subdatasets a superdataset commit records, and the commits it pins.

    Walks the *commit*, not the working tree: a subdataset added after
    ``commit`` is absent here, and one recorded at ``commit`` is included even
    if the checkout has moved on. The gitlink has to be read from each dataset's
    own parent, because ``<commit>:a/b`` cannot see inside the submodule tree
    at ``a`` -- so the walk descends one dataset at a time, using each child's
    recorded commit to read that child's own ``.gitmodules``.

    A child whose repository is missing from the checkout is still listed, with
    ``available=False``: the caller reports it rather than silently narrowing
    the hierarchy.
    """
    found: list[RecordedDataset] = []
    parent_rel = _rel_prefix or "."

    for path in _gitmodules_at(superds_path, commit):
        child_commit = gitlink_at(superds_path, commit, path)
        if child_commit is None:
            # Registered in .gitmodules but no gitlink in the tree.
            logger.debug("no gitlink for %s at %s", path, commit)
            continue

        rel_path = f"{_rel_prefix}/{path}" if _rel_prefix else path
        # abs_path is always relative to the *top* superdataset, which is where
        # _rel_prefix is rooted; superds_path here may be a nested dataset.
        abs_path = superds_path / path
        available = is_git_repo_root(abs_path)

        found.append(RecordedDataset(
            rel_path=rel_path,
            abs_path=abs_path,
            commit=child_commit,
            parent=parent_rel,
            available=available,
        ))

        if available:
            found.extend(recorded_hierarchy(
                abs_path, child_commit, _rel_prefix=rel_path,
            ))

    return found


def commit_present(repo_path: Path, commit: str) -> bool:
    """Whether ``commit`` is an object this repository actually has."""
    return git(repo_path, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0
