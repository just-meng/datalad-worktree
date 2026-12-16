# CLI reference

```bash
worktree add runs /tmp/worktrees/runs           # standalone CLI
datalad worktree-add runs /tmp/worktrees/runs   # DataLad extension, same arguments
python -m datalad_worktree add runs /tmp/worktrees/runs
```

Commands run from the superdataset root, or take `-d <path>` to name it.

## `worktree add`

```
worktree add <branch> <worktree-path> [options]

  <branch>                  branch to check out in every worktree
  <worktree-path>           path for the superdataset worktree

  -n, --dry-run             show what would be done, refusals included
  -f, --force               replace an existing worktree even if it holds
                            commits the main checkout lacks, discarding them
  --follow-parent [<commit>]
                            check each subdataset out at the commit its parent
                            records; with a commit or tag, the superdataset too
  --no-bindpaths            don't configure container bind mounts
  --no-mtimes               don't copy mtimes (Snakemake markers and
                            records included) from the main checkout
  -d, --dataset <path>      superdataset root (default: current directory)
```

Creates a worktree for the superdataset and every installed subdataset, all on `branch`.

```bash
worktree add runs /tmp/worktrees/runs      # replaces the worktree if one is already there
worktree add -f runs /tmp/worktrees/runs   # ... even if it holds commits never fetched
```

### Existing branches & worktrees

`branch` always starts at each dataset's HEAD. It is created where it is missing, and reset where it exists. A worktree already at `<worktree-path>` is deleted, branch included, and created afresh. Uncommitted changes in it are discarded. 

#### Pre-flight

Before changing anything, `add` checks every dataset. If any check fails, it refuses and touches nothing, not even an existing worktree. It refuses when:

- an existing worktree or branch holds commits the main checkout lacks, unless `-f`;
- `<worktree-path>` exists and is not a worktree this dataset may replace, or `branch` is checked out in another worktree, even with `-f`. See [What `add` and `delete` may touch](#what-add-and-delete-may-touch);
- with `--follow-parent`, the commit can't be resolved, or a subdataset lacks the commit recorded for it.

Only once every check has passed is an existing worktree deleted and the new ones created. If git still fails partway, for a reason no check can foresee (a stale lock, a full disk), `add` stops and deletes the worktrees it created. A replaced worktree stays deleted: it held nothing the main checkout lacks, or `-f` said to discard it.

#### Dry run

`-n` runs the pre-flight and stops, changing nothing. It reports the refusals, or what the real run would do: the worktree it would replace, and for each dataset where its worktree would go and whether `branch` would be new or reset.

#### git-annex in the new worktrees

In a linked worktree, annexed files only resolve once git-annex has run there, which checkout normally makes it do. In a dataset that has lost the hooks and the `* filter=annex` attribute `git annex init` installs, it doesn't. `add` then runs `git annex smudge --update` in the worktree itself and reports it as `annex`, with the dataset to run `git annex init` in to restore them.

### `--follow-parent`

By default each dataset checks out `branch` on its own, so a subdataset lands on its own branch tip. That may not be the commit the superdataset records for it. `--follow-parent` checks each subdataset out at the commit its parent records instead. All subdatasets and only those recorded by the target commit are created in the worktrees.

```bash
worktree add runs /tmp/wt --follow-parent           # as the superdataset records it now
worktree add rerun /tmp/wt --follow-parent v1.0     # as commit or tag v1.0 recorded it
```

### Containers and mtimes

The last two steps run over all the worktrees at once:

- **Container bind mounts** are configured for containers registered in the superdataset. Containers registered in a subdataset are not configured. `--no-bindpaths` skips this step.
- **mtimes are copied from the main checkout,** Snakemake's `.snakemake_timestamp` markers and `.snakemake/metadata/` records included. `--no-mtimes` skips this step.

## `worktree fetch`

```
worktree fetch [target] [options]

  [target]                  worktree path or branch name to fetch from
                            (default: the checkout this worktree came from)

  -n, --dry-run             show what would be merged, refusals included
  --no-mtimes               don't copy mtimes (Snakemake markers and
                            records included) from the target
  -d, --dataset <path>      checkout to fetch into (default: current directory)
```

Brings `target`'s commits into the checkout you are standing in, then copies mtimes from `target`.

```bash
cd /data/my-project
worktree fetch runs        # results home

cd /tmp/worktrees/runs
worktree fetch             # new code and inputs in
```

- No `target` from a main checkout is an error.
- How commits come in:
  - Where your side has no commits of its own, the fetch fast-forwards.
  - Where both sides have commits, it merges (git >= 2.38; older git refuses).
  - Where the merge would conflict, it refuses and names the paths. The usual case is both sides having moved the same subdataset.
- Uncommitted changes block it only where the fetch would overwrite them, and those paths are named. As with `git merge`, a tracked file deleted without staging the deletion doesn't block it. The fetch brings the file back with the incoming content. So a Snakemake rerun, which deletes stale outputs before its jobs run, can still be fetched.
- A dataset the worktree never changed is skipped.
- A detached HEAD in any of the worktree's datasets refuses the whole fetch.

## `worktree exec`

```
worktree exec [-d <dataset>] -- <command...>

  -d, --dataset <path>      superdataset root (default: current directory)
```

```bash
worktree exec -- datalad run --explicit -o out.dat "make out.dat"
```

Runs one command in a worktree of its own and brings its results home, so that several `datalad run` jobs can run at once. In one checkout they would race on the index and on HEAD.

- Takes a free worktree from a pool in `<git-dir>/worktree-exec/`, nested worktrees on a branch `pool-<n>`, creating one if none is free. It resets the worktree to what each dataset has checked out, runs the command at its root, fetches its commits, and returns the worktree to the pool. The pool grows to the number of jobs that ran at once.
- The worktree is set to HEAD, and cleaned of the previous job's untracked files. Ignored files, such as a uv environment, stay for the next job. Uncommitted changes in the main checkout don't reach the command.
- The worktree gets no mtimes from the main checkout: everything in it is as new as its checkout. Afterwards, `exec` copies back only the mtimes of the files the command wrote, so a byte-identical output still looks fresh in the main checkout, and nothing else changes there. Snakemake's job process, which the executor plugin runs here, is forced to run its one job and doesn't need them.
- Only preparing the worktree and fetching are serialized, by a lock in the git dir. The command runs in parallel with other `exec`s.
- If the command fails, or its results can't be fetched, the worktree is kept, its path logged, and it leaves the pool (`pool-<n>.failed`). `worktree delete <path>` removes it. `worktree delete --exec` removes the whole pool, except worktrees in use, along with lock and `.failed` files whose worktree is gone.
- Sent SIGTERM, as Snakemake sends it when a run is cancelled, `exec` passes it on to the command, waits for it to stop and returns the worktree to the pool. It keeps the worktree if the command had committed something, and exits 143 either way.
- Exits with the command's exit code, or 1 if a worktree step failed. Reports go to stderr, so stdout is the command's own.
- For Snakemake, use [snakemake-executor-plugin-worktree](https://github.com/just-meng/snakemake-executor-plugin-worktree) rather than `exec` in the rules. Snakemake deletes a rule's stale outputs in the directory its job runs in. With `exec` inside a rule that's the main checkout, and the job's worktree, checked out from HEAD, still has the old outputs.

## `worktree delete`

```
worktree delete <target> [options]
worktree delete --exec [options]

  <target>                  worktree path or branch name
  --exec                    every worktree `exec` left behind instead

  -n, --dry-run             show what would be deleted, refusals included
  --keep-branch             keep the branch, and with it any commits the
                            main checkout lacks
  -f, --force               delete despite commits the main checkout
                            lacks, discarding them
  -d, --dataset <path>      superdataset root (default: current directory)
```

Deletes the worktree in every dataset, deepest first. It does not ask for confirmation, so use `-n` to preview.

- The branch is deleted too, unless `--keep-branch`. Uncommitted changes are discarded, as `add` discards them.
- Before deleting anything, `delete` checks every worktree. Unless `-f`, it refuses and deletes nothing if any worktree has commits the main checkout lacks. With `--keep-branch` these are kept on the branch, so only a worktree with a detached HEAD is refused for them.
- It refuses, even with `-f`, a target that is not a worktree this dataset may delete. See [What `add` and `delete` may touch](#what-add-and-delete-may-touch).
- `-n` runs the same checks and stops, so it never promises a deletion the real run refuses.
- `--exec` deletes every worktree `exec` left behind: a failed job's, or one killed before it could clean up. Each is deleted as `delete <path>` would delete it, so a job's commits need `-f`. A running job's worktree is skipped: each job holds a lock on its worktree for as long as it runs, and the kernel releases it however the job ends. A job started by `exec` before 0.7.0 holds no such lock, so let those finish first.

## What `add` and `delete` may touch

`add` replaces, and `delete` deletes, only a worktree of the dataset they run in, and only when it isn't part of a superdataset's worktree. `add` also needs `branch` not to be checked out in any other worktree. Everything else is refused, whatever `-f` says: `-f` only discards commits the main checkout lacks. Each refusal names its ground:

| Ground | Message |
|---|---|
| the path is part of a superdataset's worktree | `<path> is part of <worktree>, a worktree of the superdataset <superdataset>` |
| the path is the main checkout | `<path> is this dataset's main checkout` |
| the path is anything else: a directory, another dataset's worktree | `<path> is not a worktree of this dataset` |
| the branch is checked out in another worktree | `branch '<branch>' is checked out at <path>` |
| ... which is part of a superdataset's worktree | `branch '<branch>' is checked out in <worktree>, a worktree of the superdataset <superdataset>` |

Run from a subdataset, a path inside a worktree of the whole hierarchy names that subdataset's part of it. Replacing or deleting that part would leave the superdataset's worktree with a part missing, or on another branch or commit, so only the superdataset's worktree as a whole is replaced or deleted. Named by branch, `delete` deletes a subdataset's worktree only as part of the dataset's own worktree on that branch. A branch with no worktree at all is skipped.

## `worktree list`

```
worktree list [options]

  -d, --dataset <path>      superdataset root (default: current directory)
```

`worktree` with no subcommand runs `list`, in the standalone CLI only. The listing shows the worktrees, grouped by the hierarchy each belongs to, after the superdataset's own checkout. Worktrees made from a subdataset come last, under "made from subdatasets". Without any worktree, it lists nothing.

```
master
  .             /mnt/Data/et_psychedelics
somata
  .             /mnt/Data/worktrees/somata
  processed/2p  /mnt/Data/worktrees/somata/processed/2p
  code          /mnt/Data/worktrees/somata/processed/2p/code (detached)

made from subdatasets
runs
  processed/2p  /mnt/Data/worktrees/2p-runs
```

Run from inside `processed/2p`, `runs` is listed with the hierarchies instead, since there it is a worktree of the dataset itself.

A worktree directory deleted by other means (`rm -rf`) is pruned first, so it doesn't appear.

## `worktree <branch>`

```
worktree <branch>

  <branch>                  branch whose worktree path to print
```

Prints the path of the worktree checking out `branch`, and nothing else, for use with `cd`. Standalone CLI only.

```fish
cd (worktree runs)          # into the runs worktree
cd (worktree master)        # back to the main checkout
```

- It works from anywhere inside a dataset, main checkout or worktree. The lookup starts at the innermost dataset around the current directory, so from inside `code` it prints the `code` worktree, not the top of the hierarchy.
- A dataset with no worktree on `branch` is passed over for the dataset that contains it.
- The main checkout counts, so its branch leads back home.
- With no worktree on `branch`, it prints an error to stderr, nothing to stdout, and exits 1.
- A branch named `add`, `fetch`, `delete` or `list` runs that command instead.

An empty result is not an error to `cd` itself: fish's `cd` with no argument goes to `$HOME`, and bash's `cd ""` stays put. To stop on a failed lookup, use a function:

```fish
function wcd; set -l p (worktree $argv); and cd $p; end
```
