# Changelog

User-facing changes per release. Behaviour is documented in [docs/cli.md](docs/cli.md).

## Unreleased

### Fixed

- `add` and `fetch` leave a file alone when its mtime already matches. Re-stamping it anyway moved its ctime, which git's index checks, so the next `git status` hashed every regular file again, through git-annex's clean filter under `* filter=annex`: 73.6 s in one subdataset after a `fetch`, against 0.0 s in the checkout it came from.

## 0.7.1 (2026-12-17)

### Fixed

- `delete --exec` also removes the `pool-<n>.lock` and `pool-<n>.failed` files left without a worktree, such as a slot claimed while a run was being stopped, and keeps a lock a starting job holds. They piled up in `<git-dir>/worktree-exec/`, since only a worktree's own files went with it.

## 0.7.0 (2026-12-15)

### Added

- `delete --exec` deletes every worktree `exec` left behind, such as a failed job's, and skips a running job's. Deleting them meant one `delete` per worktree, and nothing told a running job's worktree from a leftover.

### Changed

- `exec` reuses its worktrees, from a pool in `<git-dir>/worktree-exec/`, instead of creating and deleting one per job. Checking out the 41k-file hierarchy for every job, under the lock all jobs share, was what remained of the queuing: 64 jobs of 8 s at `-j 16` went from 248.8 s to 58.6 s with the pool in place, 95.7 s on a first run that creates it, against 537.5 s serially. A failed job's worktree leaves the pool and is kept for inspection, as before.
- `exec` checks out a job's worktree without copying mtimes into it, and afterwards copies back only the mtimes of the files the job wrote, not of every file. Both steps run under the lock all jobs share; stamping 41k files in each was most of the 10.6 s each job held it, so parallel jobs mostly queued: 174 Snakemake jobs at `-j 16` took 28.7 min. A job's Snakemake process is forced to run its one job and doesn't need them.

### Fixed

- `exec` deletes its worktree when it's sent SIGTERM, as Snakemake sends it to every running job when a run is cancelled. Each cancelled job left its worktree behind in `<git-dir>/worktree-exec/`. A worktree whose command had committed something is still kept.

## 0.6.0 (2026-12-04)

### Changed

- When `add` refuses because a subdataset's branch is checked out as part of a superdataset's worktree, it names that worktree and the superdataset. The bare path left unclear why `-f` didn't replace it (#52).
- `list` shows worktrees made from a subdataset last, under "made from subdatasets". They were listed like the superdataset's own hierarchies, under their branch (#51).
- `list` shows only the superdataset's own checkout in its main group. The subdatasets' checkouts were listed there whenever any worktree had been made from them, so the group grew with every unrelated worktree.
- `delete`, and `add` when it replaces a worktree, show a progress line while each worktree is being deleted, as `add` already did while creating one. Progress lines name the step: `... creating code`, `... deleting code`. Deleting can take minutes, and the terminal stayed silent until it finished.

### Fixed

- `python -m datalad_worktree` exits with the command's exit code. It exited 0 whatever happened, so the Snakemake executor, which runs it, reported a job whose command failed as a success, and on a rerun accepted the job's stale output.
- `fetch` no longer fails with "merge failed: fatal: stash failed" when it merges a diverged dataset. `git merge` saves local changes with `git stash create` first, which under parallel `exec` jobs now and then failed silently. `fetch` now builds the merge commit with `git merge-tree` and fast-forwards to it, which never stashes. The merge commit is the same.
- `add` and `delete` touch only a worktree of the dataset they run in that isn't part of a superdataset's worktree, and `add` only a branch that isn't checked out elsewhere. Run from a subdataset, both used to replace or delete that subdataset's part of a superdataset's worktree, silently leaving the superdataset's worktree with a part missing or on another branch; and `delete <branch>` run from a superdataset deleted worktrees made from its subdatasets. Everything else is now refused, even with `-f`, by a message that names its ground: the path or the branch. A refused path used to read "worktree root already exists", and `delete <main checkout>` was skipped rather than refused.

## 0.5.0 (2026-12-03)

### Added

- `exec` runs a command in a throwaway worktree, fetches its commits and deletes the worktree, so that several `datalad run` jobs, from Snakemake for example, can run at once. The job runs on HEAD. For Snakemake, it's used through snakemake-executor-plugin-worktree.
- `worktree <branch>` prints the path of the worktree on `branch`, so `cd (worktree runs)` gets you there.
- `add` and `fetch` carry Snakemake's provenance records (`.snakemake/metadata/`) along with mtimes, so a fetched output no longer reruns for "code has changed since last execution".

### Changed

- Copying mtimes, in `add` and `fetch`, is about 4x faster: 5.5 s to 1.2 s for 42k tracked files. It now joins paths as strings instead of building `pathlib` objects for each one.
- A directory's mtime is copied only if no tracked file inside it differs between the two sides.
- Python API: `mtimes.resolve_worktree_target()` is gone, and `main_working_tree()` moves to `fetch`; `fetch.resolve_fetch_source()` resolves a worktree path or branch.

### Fixed

- `fetch` no longer refuses to overwrite an unstaged deletion, which `git merge` itself overwrites. Snakemake deletes stale outputs before rerunning a job, so every rerun shipped from a worktree was refused with "fetching would overwrite uncommitted changes".
- `add` repairs annexed files that would otherwise be broken links in the new worktree, when the dataset has lost git-annex's hooks and attributes, and says to run `git annex init` there.
- `add --follow-parent` reports a recorded but uninstalled subdataset as skipped once, not twice, so the summary counts it once.
- `datalad worktree-list` no longer crashes with "'str' object has no attribute 'resolve'" when there are worktrees to list.
- `datalad worktree-add` no longer fails when it replaces an existing worktree. It reported deleting the old one as errors and exited 1.
- `datalad worktree-add -n` and `datalad worktree-delete -n` count each worktree once in their summary, like the CLI. They counted replacing a worktree, or deleting its branch, as one more, and `worktree-delete -n` said "deleted". `datalad worktree-fetch` now ends with the CLI's "N fetched, M failed from <worktree>" line.

## 0.4.0 (2026-10-05)

### Breaking

- `remove` is renamed `delete`; `worktree` alone runs `list`.
- `add` takes `<branch> <worktree-path>`, in that order.
- `add` replaces an existing worktree by default; `-f` now only discards commits the main checkout lacks.
- `add` always starts the branch at each dataset's HEAD; `--no-create-branch` is gone.
- `delete` deletes the branch by default (`--keep-branch` opts out), discards uncommitted changes, and no longer prompts; `--delete-branch` and `-y` are gone.
- `--no-color` is gone; colour is off when output is not a terminal.
- Python API: `create_nested_worktrees(replace=)` is gone.

### Added

- `worktree fetch`: bring a worktree's results home, or new code and inputs into it.
- `add --follow-parent [<commit>]`: check subdatasets out at the commits their parent records.
- `add` configures container bind mounts (`--no-bindpaths` skips).
- `add` copies mtimes from the main checkout, Snakemake markers included (`--no-mtimes` skips).
- `delete -n`.

### Changed

- `add` and `delete` are all-or-nothing: every check runs first, and `-n` runs the same checks.
- `add` rolls back the worktrees it created if git fails partway.
- `list` groups by hierarchy and prunes worktrees deleted by other means.
- Pastel report colours, `delete` in pink.

### Fixed

- The main working tree is never deleted.
- Works with current DataLad (no deprecated `eval_results` import).

## 0.3.0 and earlier

See the git history.
