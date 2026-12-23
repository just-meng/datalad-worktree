"""
Carry file mtimes between a worktree and the checkout it was made from.

A freshly checked-out worktree gives every file the time it was written, so
the mtime *ordering* between inputs and outputs -- which for a make-style
pipeline (Snakemake, Make, redo) *is* the up-to-date state -- is lost. It is
not merely lost but systematically inverted: ``worktree add`` checks out the
superdataset first and each subdataset after, so every file in a ``code/``
subdataset ends up newer than every derived output in the superdataset, i.e.
exactly the "all your code changed" signal.

This module copies each file's mtime from the working tree the worktree was
created from, as the final step of ``worktree add``, and back the other way
as the final step of ``worktree fetch``.

Three properties keep it safe:

- Paths are matched on **blob OID**, not on name. A worktree created from a
  different ref only inherits mtimes for content that is byte-identical;
  anything that genuinely differs keeps its checkout mtime, so the operation
  can never claim freshness for content the worktree does not have.
- ``follow_symlinks=False`` is required, not stylistic. Annexed files are
  symlinks into ``.git/annex/objects``, and that object store is shared with
  the main repository -- the same inode. Writing through the link would
  mutate the source dataset's (mode 444) annex objects, and would be a no-op
  for the consumer anyway: Snakemake reads the symlink's own mtime.
- **Unlocked** annexed files are skipped entirely; see
  ``unlocked_annex_paths``. Stamping them is what makes git re-hash gigabytes
  on the next ``git status``, and under ``annex.thin`` it reaches the shared
  object store that the point above is careful to protect.

Snakemake's ``.snakemake_timestamp`` marker is carried along with the
directory it sits in, although it is untracked; see ``_timestamp_markers``.
So are Snakemake's provenance records; see ``_snakemake_records``. All of it
is carried only for paths both sides provably share; see ``shared_paths``.

Reconstructing mtimes from commit dates (the ``git-restore-mtime`` approach)
is deliberately not used: these repositories are routinely rewritten by
``jj squash``/rebase housekeeping, which would make every file look new.

See https://blog.datalad.org/posts/snakemake-datalad-worktree/
"""

from __future__ import annotations

import base64
import binascii
import logging
import os
import shutil
import subprocess
from collections.abc import Iterable, Iterator
from pathlib import Path

from datalad_worktree.core import (
    WorktreeReport,
    WorktreeResult,
    git,
)

logger = logging.getLogger(__name__)

# `ls-tree` modes worth stamping. 160000 (a submodule gitlink) is excluded:
# it is not a file in this worktree, it is where another one is mounted.
BLOB_MODES = frozenset({"100644", "100755", "120000"})

# Modes that are a real file rather than a symlink -- the only ones that can
# be an unlocked annexed file.
_FILE_MODES = frozenset({"100644", "100755"})

# An annex pointer file is one short line, so the blob size from `ls-tree -l`
# rules almost every blob out without reading any content.
_POINTER_PREFIX = b"/annex/objects/"
_POINTER_MAX_BYTES = 1024

# `status --porcelain` index codes that carry a second, NUL-separated path.
_TWO_PATH_CODES = frozenset({"R", "C"})

# Where Snakemake keeps a directory() output's mtime; see `_timestamp_markers`.
SNAKEMAKE_TIMESTAMP = ".snakemake_timestamp"

# Snakemake's per-output provenance records and the markers of jobs that
# started but never finished, relative to the directory it was run from; see
# `_snakemake_records`.
SNAKEMAKE_METADATA = Path(".snakemake", "metadata")
SNAKEMAKE_INCOMPLETE = Path(".snakemake", "incomplete")


def _tracked_entries(repo_path: Path) -> list[tuple[str, str, int, str]]:
    """
    ``(mode, oid, size, path)`` for every tracked blob at HEAD.

    ``-l`` adds the blob size, which is what lets the annex-pointer check
    below reject almost everything without reading any content.
    """
    result = git(repo_path, "ls-tree", "-r", "-l", "-z", "HEAD")
    if result.returncode != 0:
        logger.debug("ls-tree failed in %s: %s", repo_path, result.stderr.strip())
        return []

    entries: list[tuple[str, str, int, str]] = []
    for record in result.stdout.split("\0"):
        if not record:
            continue
        # "<mode> SP <type> SP <oid> SP <size> TAB <path>"; -z leaves paths
        # unquoted, and <size> is space-padded (and "-" for a gitlink).
        meta, _, path = record.partition("\t")
        fields = meta.split()
        if len(fields) != 4:
            continue
        mode, _type, oid, raw_size = fields
        if mode not in BLOB_MODES:
            continue
        entries.append((mode, oid, int(raw_size) if raw_size.isdigit() else 0, path))
    return entries


def _blob_heads(repo_path: Path, oids: list[str]) -> dict[str, bytes]:
    """
    First bytes of each blob, in one ``cat-file --batch`` call.

    Only enough bytes to recognise a pointer are kept, so the result stays
    small no matter how many candidates are passed in.
    """
    if not oids:
        return {}

    proc = subprocess.run(
        ["git", "-C", str(repo_path), "cat-file", "--batch"],
        input=("\n".join(oids) + "\n").encode(),
        capture_output=True,
    )
    if proc.returncode != 0:
        logger.debug("cat-file --batch failed in %s", repo_path)
        return {}

    out = proc.stdout
    heads: dict[str, bytes] = {}
    pos = 0
    for oid in oids:
        newline = out.find(b"\n", pos)
        if newline == -1:
            break
        header = out[pos:newline].split()
        if len(header) != 3:
            # "<oid> missing" -- no content follows, so only the line is used.
            pos = newline + 1
            continue
        start = newline + 1
        heads[oid] = out[start:start + len(_POINTER_PREFIX)]
        pos = start + int(header[2]) + 1  # content, then its trailing newline
    return heads


def unlocked_annex_paths(
    repo_path: Path, entries: list[tuple[str, str, int, str]],
) -> set[str]:
    """
    Which of ``repo_path``'s ``_tracked_entries`` are *unlocked* annexed files.

    git-annex tracks a file either locked -- a symlink into
    ``.git/annex/objects`` -- or unlocked, committed as a regular file whose
    blob is a one-line pointer while the working tree holds the content.

    Their mtimes must not be copied, for two independent reasons.

    Git's index is a stat cache: each entry records the mtime at which the
    content was last verified, and ``git status`` skips hashing while that
    still matches. Re-stamping a *symlink* is free to re-verify, because git
    only re-reads the link target. Re-stamping an unlocked annexed file
    invalidates its entry, so git must re-read and re-hash the whole file
    through git-annex's clean filter. Measured on one real dataset: stamping
    10099 symlinks cost the next ``git status`` 0.11 s, while stamping 28
    unlocked files totalling 3.71 GB cost it 152 s.

    It is also the one case where stamping can reach the shared annex object
    store. Under ``annex.thin`` an unlocked file *is* a hardlink to its annex
    object, so ``os.utime`` would move the object's own mtime -- precisely
    what ``follow_symlinks=False`` protects against for locked files.
    """
    candidates = [
        (oid, path)
        for mode, oid, size, path in entries
        if mode in _FILE_MODES and 0 < size <= _POINTER_MAX_BYTES
    ]
    heads = _blob_heads(repo_path, [oid for oid, _ in candidates])
    return {
        path for oid, path in candidates
        if heads.get(oid, b"").startswith(_POINTER_PREFIX)
    }


def dirty_paths(repo_path: Path, paths: list[str] | None = None) -> set[str]:
    """
    Tracked paths whose working-tree content differs from HEAD.

    Only among ``paths``, if given: ``git status`` then refreshes only those
    entries of the index, not every tracked file's.

    Their mtimes describe content the worktree does not have, so they must
    not be copied. OID matching alone does not catch this: a file modified
    in the working tree still has the *committed* blob that the worktree
    checked out.
    """
    if paths == []:
        return set()
    result = subprocess.run(
        ["git", "-C", str(repo_path), "status", "--porcelain", "-z", "-uno",
         "--ignore-submodules=all",
         *(["--pathspec-from-file=-", "--pathspec-file-nul"] if paths else [])],
        input="\0".join(paths or []), capture_output=True, text=True,
    )
    if result.returncode != 0:
        logger.debug("status failed in %s: %s", repo_path, result.stderr.strip())
        return set()

    fields = [f for f in result.stdout.split("\0") if f]
    dirty: set[str] = set()
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if len(record) < 4:
            continue
        dirty.add(record[3:])
        # A rename or copy is reported as "<new>\0<old>": both are suspect.
        if record[0] in _TWO_PATH_CODES and index < len(fields):
            dirty.add(fields[index])
            index += 1
    return dirty


def shared_paths(
    reference: Path, worktree: Path, changed_since: int | None = None,
) -> tuple[list[str], list[str]]:
    """
    ``(files, dirs)`` whose state can be carried from ``reference`` to ``worktree``.

    A file qualifies when it is tracked in both, holds the identical blob in
    both, is clean on *both* sides, and is not an unlocked annexed file.

    Both sides have to be clean because a dirty path's mtime describes
    content that side's HEAD does not have. In the reference that would
    export a timestamp for content the target never received; in the target
    it would overwrite the timestamp of uncommitted local work with one that
    claims the reference's content. ``worktree fetch`` ships into a checkout
    that is allowed to be dirty, so the second case is routine.

    A directory qualifies when it holds a qualifying file and no tracked file
    that does not -- because Snakemake judges a ``directory()`` output by the
    directory alone, so its state vouches for everything inside. Directories
    are listed deepest first, and the root is excluded: it holds a ``.git``
    file and subdataset mounts the reference root does not.

    With ``changed_since`` (ns), only files whose mtime in ``reference`` is
    later than that are considered: what a job wrote into a worktree checked
    out without mtimes. Every other file then keeps its mtime, and taints
    its directories, and only these few are checked for local changes.
    """
    ref_entries = _tracked_entries(reference)
    if not ref_entries:
        return [], []

    ref_blobs = {path: oid for _mode, oid, _size, path in ref_entries}
    wt_blobs = {path: oid for _mode, oid, _size, path in _tracked_entries(worktree)}
    candidates = ref_entries
    if changed_since is not None:
        ref = os.fspath(reference)
        candidates = [e for e in ref_entries
                      if _mtime_ns(f"{ref}/{e[3]}") > changed_since]
    paths = None if changed_since is None else [e[3] for e in candidates]
    dirty = dirty_paths(reference, paths) | dirty_paths(worktree, paths)
    # Same blob on both sides, so the reference's lock state is the worktree's.
    unlocked = unlocked_annex_paths(reference, candidates)

    identical = {
        path for _mode, oid, _size, path in candidates
        if path not in dirty and wt_blobs.get(path) == oid
    }
    files = sorted(identical - unlocked)
    # An unlocked file is skipped for cost, not because it differs.
    tainted = set(parent_dirs((ref_blobs.keys() | wt_blobs.keys()) - identical))
    dirs = [d for d in parent_dirs(identical) if d not in tainted]
    return files, dirs


def _mtime_ns(path: str) -> int:
    try:
        return os.lstat(path).st_mtime_ns
    except OSError:
        return 0


def parent_dirs(paths: Iterable[str]) -> list[str]:
    """
    Every directory containing one of ``paths``, deepest first, root excluded.

    Plain string slicing, not ``PurePosixPath``: this runs over every tracked
    path, and pathlib's object overhead made it about 1 s per 30k paths. A
    directory already seen has had its ancestors added, so the walk stops
    there.
    """
    dirs: set[str] = set()
    for path in paths:
        parent = path
        while (cut := parent.rfind("/")) > 0:
            parent = parent[:cut]
            if parent in dirs:
                break
            dirs.add(parent)
    return sorted(dirs, key=lambda d: (d.count("/"), d), reverse=True)


def _stamp(source: str, target: str) -> bool:
    """
    Copy one path's atime/mtime. Returns whether it happened.

    Either side may be missing -- a worktree checked out from another ref,
    a reference file dropped by ``datalad drop`` -- which is not an error.

    A target whose mtime already matches is left alone. ``utime`` sets the
    ctime to now even when the times it writes are unchanged, and git's index
    checks ctime, so every regular file stamped would be hashed again by the
    next ``git status`` -- through git-annex's clean filter where
    ``* filter=annex`` is set. Measured after a ``fetch`` that had re-stamped
    565 unchanged regular files: 73.6 s for that ``git status``, against 0.0 s
    in the checkout they came from.
    """
    try:
        st = os.lstat(source)
        if os.lstat(target).st_mtime_ns == st.st_mtime_ns:
            return True
        os.utime(
            target,
            ns=(st.st_atime_ns, st.st_mtime_ns),
            follow_symlinks=False,  # never write through an annex symlink
        )
    except OSError as error:
        logger.debug("Could not copy mtime %s -> %s: %s", source, target, error)
        return False
    return True


def _copy(source: str, target: str) -> bool:
    """Copy one untracked file, mtime included. Returns whether it happened."""
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(source, target, follow_symlinks=False)
    except OSError as error:
        logger.debug("Could not copy %s -> %s: %s", source, target, error)
        return False
    return True


def _timestamp_markers(reference: Path, dirs: list[str]) -> list[str]:
    """
    Snakemake's ``.snakemake_timestamp`` markers in the shared directories.

    For a ``directory()`` output Snakemake reads this file's mtime instead of
    the directory's own whenever the file exists, and ``snakemake --touch``
    stamps only the file. It is conventionally gitignored, so a worktree never
    has it: Snakemake there falls back to the directory mtime, which ``--touch``
    never moved, and reruns a job the reference considers up to date.
    """
    ref = os.fspath(reference)
    return [
        f"{d}/{SNAKEMAKE_TIMESTAMP}" for d in dirs
        if os.path.isfile(f"{ref}/{d}/{SNAKEMAKE_TIMESTAMP}")
    ]


def _record_key(record: Path, records_dir: Path) -> str | None:
    """
    The output path a Snakemake record file is about, or ``None``.

    Snakemake names the file after the urlsafe-base64 output path, split into
    ``@``-prefixed parent directories when that exceeds the filesystem's name
    limit (``FilePersistence._record_path``).
    """
    encoded = "".join(
        part.removeprefix("@") for part in record.relative_to(records_dir).parts
    )
    try:
        return base64.urlsafe_b64decode(encoded).decode()
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None


def _snakemake_records(reference: Path, worktree: Path, shared: set[str]) -> list[str]:
    """
    Snakemake's provenance records for the shared outputs.

    Besides mtimes, Snakemake reruns a job when the code, input set or params
    stored in its output's record differ from the current rule. Git does not
    carry ``.snakemake/metadata/``, so each checkout keeps the record of its
    *own* last run: in the reported case, 17 fetched jobs whose outputs were
    newer than all their inputs reran for "code has changed since last
    execution". Outputs marked incomplete on either side are left out. Only
    Snakemake's default file backend is read, run from the dataset root.
    """
    records_dir = reference / SNAKEMAKE_METADATA
    selected: list[str] = []
    for record in records_dir.rglob("*"):
        key = _record_key(record, records_dir) if record.is_file() else None
        if key is None or key.rstrip("/") not in shared:
            continue
        relative = record.relative_to(records_dir)
        if any((side / SNAKEMAKE_INCOMPLETE / relative).exists()
               for side in (reference, worktree)):
            continue
        selected.append(str(SNAKEMAKE_METADATA / relative))
    return selected


def copy_mtimes(
    reference: Path, worktree: Path, changed_since: int | None = None,
) -> dict[str, int]:
    """
    Carry the state a make-style pipeline reads from one working tree to another.

    Every kind -- file and directory mtimes, timestamp markers, provenance
    records -- is carried only for ``shared_paths``. Returns how many of each
    were carried. Order matters: creating a marker or a record moves its
    parent directory's mtime, so directories are stamped last.

    Raises
    ------
    OSError
        If ``os.utime`` cannot leave symlinks alone on this platform.
        Degrading to following them would silently rewrite the shared annex
        object store.
    """
    if os.utime not in os.supports_follow_symlinks:
        raise OSError("os.utime does not support follow_symlinks on this platform")

    files, dirs = shared_paths(reference, worktree, changed_since)
    steps = [
        ("snakemake records", _copy,
         _snakemake_records(reference, worktree, {*files, *dirs})),
        ("markers", _copy, _timestamp_markers(reference, dirs)),
        ("files", _stamp, files),
        ("dirs", _stamp, dirs),
    ]
    # String joins, not Path objects: this runs once per tracked path, and
    # pathlib's overhead was most of the cost (2.5 s of 5.6 s for 84k paths).
    ref, wt = os.fspath(reference), os.fspath(worktree)
    return {
        name: sum(carry(f"{ref}/{path}", f"{wt}/{path}") for path in paths)
        for name, carry, paths in steps
    }


def sync_dataset(
    dataset_path: str,
    source: Path,
    worktree_path: Path,
    branch: str,
    changed_since: int | None = None,
) -> Iterator[WorktreeReport]:
    """Copy mtimes into one working tree and report the result."""
    def report(result: WorktreeResult, message: str) -> WorktreeReport:
        return WorktreeReport(
            dataset_path=dataset_path,
            source=source,
            destination=worktree_path,
            result=result,
            branch=branch,
            message=message,
        )

    try:
        counts = copy_mtimes(source, worktree_path, changed_since)
    except OSError as error:
        yield report(WorktreeResult.FAILED, str(error))
        return

    shown = ", ".join(f"{n} {name}" for name, n in counts.items()
                      if n or name in ("files", "dirs"))
    yield report(WorktreeResult.MTIMES_SYNCED, f"{shown} from {source}")
