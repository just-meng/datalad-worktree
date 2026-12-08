"""
DataLad command interfaces for worktree-add, worktree-list, worktree-delete,
worktree-fetch and worktree-exec.

Requires DataLad to be installed.
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

try:
    import datalad.support.ansi_colors as ac
    from datalad.interface.base import Interface, build_doc, eval_results
    from datalad.interface.results import get_status_dict
    from datalad.interface.utils import default_result_renderer
    from datalad.support.constraints import EnsureNone, EnsureStr
    from datalad.support.param import Parameter
    from datalad.ui import ui

    _ACTIONS = ("worktree-add", "worktree-delete", "worktree-fetch")
    _COLOURS = {"red": ac.RED, "green": ac.GREEN, "yellow": ac.YELLOW,
                "cyan": ac.CYAN, "pink": ac.MAGENTA}

    def _report(res: dict):
        """The ``WorktreeReport`` a result dict was made from."""
        from datalad_worktree.core import WorktreeReport, WorktreeResult

        return WorktreeReport(
            dataset_path=res.get("dataset_path") or ".",
            source=Path(res.get("source", "")),
            destination=Path(res.get("path", "")),
            result=WorktreeResult[res["result"]],
            branch=res.get("branch", ""),
            message=res.get("message") or "",
        )

    def _render(res: dict, **kwargs) -> None:
        """Render one result the way the CLI does, via ``cli.describe``."""
        from datalad_worktree.cli import describe

        if res.get("action") not in _ACTIONS:
            default_result_renderer(res)
            return
        verb, colour, text, note = describe(_report(res))
        pad = " " * max(1, 7 - len(verb))
        note = f" {ac.color_word(note, ac.WHITE)}" if note else ""
        ui.message(f"{ac.color_word(verb, _COLOURS[colour])}{pad}{text}{note}")

    def _status(result) -> str:
        """The DataLad status of a ``WorktreeResult``, the same for every command."""
        from datalad_worktree.core import SKIPPED_RESULTS, WorktreeResult

        if result == WorktreeResult.FAILED:
            return "error"
        return "notneeded" if result in SKIPPED_RESULTS else "ok"

    def _summary(command: str, results) -> str:
        """``cli.summary`` over the reports these result dicts were made from."""
        from datalad_worktree.cli import summary

        mine = [r for r in results if r.get("action") == f"worktree-{command}"]
        dry_run = any(r.get("dry_run") for r in mine)
        where = next((r["worktree_root"] for r in mine if r.get("worktree_root")), None)
        return summary(command, [_report(r) for r in mine], dry_run, where)

    # ── worktree-add ─────────────────────────────────────────────────────

    @build_doc
    class WorktreeAdd(Interface):
        """Create nested git worktrees for a DataLad dataset hierarchy.

        Creates a git worktree for the superdataset and every installed
        subdataset, mirroring the nested structure under a new root
        directory. Each worktree is on the specified branch, created where
        it is missing and reset to the dataset's HEAD where it exists.

        Runs a pre-flight check before creating anything. If any dataset
        would fail (e.g. branch already checked out elsewhere), no
        worktrees are created.

        Examples::

            # Create worktrees under /tmp/wt on branch 'feature/x'
            datalad worktree-add feature/x /tmp/wt

            # Dry run
            datalad worktree-add --dry-run dev/experiment /tmp/wt
        """

        custom_result_renderer = staticmethod(_render)

        @staticmethod
        def custom_result_summary_renderer(results):
            ui.message(_summary("add", results))

        _params_ = dict(
            branch=Parameter(
                args=("branch",),
                doc="Branch name to create/checkout in every worktree",
                constraints=EnsureStr(),
            ),
            worktree_path=Parameter(
                args=("worktree_path",),
                doc="Full path for the superdataset worktree",
                constraints=EnsureStr(),
            ),
            dataset=Parameter(
                args=("-d", "--dataset"),
                doc="Path to the superdataset (default: current directory)",
                constraints=EnsureStr() | EnsureNone(),
            ),
            follow_parent=Parameter(
                args=("--follow-parent",),
                doc="""Take each subdataset's state from the commit its parent
                records instead of from the branch name. Given a commit, put
                the superdataset there too, so the whole hierarchy mirrors the
                state that commit recorded""",
                nargs="?",
                const="HEAD",
                default=None,
                metavar="COMMIT",
            ),
            force=Parameter(
                args=("-f", "--force"),
                doc="""Replace an existing worktree even if it holds commits
                the main checkout lacks, discarding them. A worktree at the
                destination is replaced by default; this only lifts the
                refusal that protects unmerged work""",
                action="store_true",
                default=False,
            ),
            dry_run=Parameter(
                args=("-n", "--dry-run"),
                doc="Show what would be done without doing it",
                action="store_true",
                default=False,
            ),
            no_bindpaths=Parameter(
                args=("--no-bindpaths",),
                doc="""Don't configure container bind mounts for
                datalad containers-run""",
                action="store_true",
                default=False,
            ),
            no_mtimes=Parameter(
                args=("--no-mtimes",),
                doc="""Don't copy file mtimes from the source working
                trees into the created worktrees""",
                action="store_true",
                default=False,
            ),
        )

        @staticmethod
        @eval_results
        def __call__(
            branch,
            worktree_path,
            dataset=None,
            force=False,
            follow_parent=None,
            dry_run=False,
            no_bindpaths=False,
            no_mtimes=False,
        ):
            from datalad.distribution.dataset import require_dataset

            from datalad_worktree.add import create_nested_worktrees
            from datalad_worktree.cli import progress
            from datalad_worktree.core import WorktreeResult

            ds = require_dataset(
                dataset,
                check_installed=True,
                purpose="create nested worktrees",
            )

            superds_path = Path(ds.path)
            worktree_root = Path(worktree_path).resolve()

            for report in create_nested_worktrees(
                superds_path=superds_path,
                worktree_path=Path(worktree_path),
                branch=branch,
                discard_unmerged=force,
                follow_parent=follow_parent is not None,
                at_commit=(None if follow_parent in (None, "HEAD")
                           else follow_parent),
                dry_run=dry_run,
                configure_containers=not no_bindpaths,
                preserve_mtimes=not no_mtimes,
            ):
                if report.result == WorktreeResult.STARTING:
                    # Progress indicator — render directly, don't yield
                    # as a DataLad result (it's not a final state)
                    ui.message(progress(report))
                    continue

                yield get_status_dict(
                    action="worktree-add",
                    ds=ds,
                    path=str(report.destination),
                    status=_status(report.result),
                    message=report.message,
                    source=str(report.source),
                    dataset_path=report.dataset_path,
                    branch=report.branch,
                    result=report.result.name,
                    dry_run=dry_run,
                    worktree_root=str(worktree_root),
                    type="dataset",
                )

    # ── worktree-list ────────────────────────────────────────────────────

    @build_doc
    class WorktreeList(Interface):
        """List all worktrees across a DataLad dataset hierarchy.

        Shows all git worktrees for the superdataset and every installed
        subdataset. Only datasets with additional worktrees (beyond the
        main working directory) are shown.

        Examples::

            datalad worktree-list
            datalad worktree-list -d /data/my-superdataset
        """

        @staticmethod
        def custom_result_renderer(res, **kwargs):
            # Grouped output is handled entirely by the summary renderer.
            if res["action"] != "worktree-list":
                default_result_renderer(res)

        @staticmethod
        def custom_result_summary_renderer(results):
            from datalad_worktree.list_cmd import DETACHED_LABEL, listing

            entries = (
                (res.get("dataset_path", "."), Path(res.get("path", "")),
                 res.get("branch", "") or DETACHED_LABEL, res.get("is_main", False))
                for res in results
                if res.get("action") == "worktree-list"
            )
            for kind, text, note in listing(entries):
                if kind == "section":
                    ui.message("\n" + ac.color_word(text, ac.WHITE))
                elif kind == "heading":
                    ui.message(ac.color_word(text, ac.GREEN))
                else:
                    ui.message(text + (ac.color_word(note, ac.WHITE) if note else ""))

        _params_ = dict(
            dataset=Parameter(
                args=("-d", "--dataset"),
                doc="Path to the superdataset (default: current directory)",
                constraints=EnsureStr() | EnsureNone(),
            ),
        )

        @staticmethod
        @eval_results
        def __call__(dataset=None):
            from datalad.distribution.dataset import require_dataset

            from datalad_worktree.list_cmd import extra_worktrees, list_nested_worktrees

            ds = require_dataset(
                dataset,
                check_installed=True,
                purpose="list worktrees",
            )

            results = list_nested_worktrees(Path(ds.path))
            for dataset_path, wt, is_main in extra_worktrees(results):
                yield get_status_dict(
                    action="worktree-list",
                    ds=ds,
                    path=str(wt.path),
                    status="ok",
                    dataset_path=dataset_path,
                    branch=wt.branch or "",
                    commit=wt.commit,
                    is_main=is_main,
                    type="dataset",
                )

    # ── worktree-delete ──────────────────────────────────────────────────

    @build_doc
    class WorktreeDelete(Interface):
        """Delete nested worktrees by path or branch name.

        Accepts either a worktree path or a branch name. Deletes the
        corresponding worktree from each dataset in the hierarchy.
        Datasets that don't have a matching worktree are skipped.

        Examples::

            # Delete by path
            datalad worktree-delete /tmp/wt/my-feature

            # Delete by branch name
            datalad worktree-delete feature/x

            # Delete the worktrees but keep the branch
            datalad worktree-delete --keep-branch feature/x

            # Delete the worktrees worktree-exec left behind
            datalad worktree-delete --exec
        """

        custom_result_renderer = staticmethod(_render)

        @staticmethod
        def custom_result_summary_renderer(results):
            ui.message(_summary("delete", results))

        _params_ = dict(
            target=Parameter(
                args=("target",),
                nargs="?",
                doc="Worktree path or branch name to delete",
                constraints=EnsureStr() | EnsureNone(),
            ),
            exec_worktrees=Parameter(
                args=("--exec",),
                dest="exec_worktrees",
                doc="Delete instead every worktree worktree-exec left "
                    "behind, except a running job's",
                action="store_true",
                default=False,
            ),
            dataset=Parameter(
                args=("-d", "--dataset"),
                doc="Path to the superdataset (default: current directory)",
                constraints=EnsureStr() | EnsureNone(),
            ),
            dry_run=Parameter(
                args=("-n", "--dry-run"),
                doc="Show what would be deleted, and what would be refused",
                action="store_true",
                default=False,
            ),
            keep_branch=Parameter(
                args=("--keep-branch",),
                doc="Keep the branch, and with it any commits the main "
                    "checkout lacks. By default it is deleted too",
                action="store_true",
                default=False,
            ),
            force=Parameter(
                args=("-f", "--force"),
                doc="Delete despite commits the main checkout lacks, "
                    "discarding them",
                action="store_true",
                default=False,
            ),
        )

        @staticmethod
        @eval_results
        def __call__(
            target=None,
            dataset=None,
            exec_worktrees=False,
            keep_branch=False,
            force=False,
            dry_run=False,
        ):
            from datalad.distribution.dataset import require_dataset

            from datalad_worktree.cli import progress
            from datalad_worktree.core import WorktreeResult
            from datalad_worktree.delete import delete_nested_worktrees
            from datalad_worktree.exec_cmd import delete_exec_worktrees

            if (target is None) != exec_worktrees:
                raise ValueError("give either a target or --exec")
            ds = require_dataset(
                dataset,
                check_installed=True,
                purpose="delete nested worktrees",
            )

            options = dict(delete_branch=not keep_branch, force=force,
                           dry_run=dry_run)
            reports = (
                delete_exec_worktrees(Path(ds.path), **options) if exec_worktrees
                else delete_nested_worktrees(Path(ds.path), target, **options)
            )
            for report in reports:
                if report.result == WorktreeResult.STARTING:
                    ui.message(progress(report))
                    continue
                yield get_status_dict(
                    action="worktree-delete",
                    ds=ds,
                    path=str(report.destination),
                    status=_status(report.result),
                    message=report.message,
                    dataset_path=report.dataset_path,
                    branch=report.branch,
                    result=report.result.name,
                    dry_run=dry_run,
                    type="dataset",
                )

    # ── worktree-fetch ───────────────────────────────────────────────────

    @build_doc
    class WorktreeFetch(Interface):
        """Fast-forward a worktree's commits into this checkout, mtimes included.

        The counterpart of ``worktree-add``: run the long pipeline in a
        worktree, then bring the results home. A plain merge or rebase gets
        the content right and the mtimes wrong -- git moves only what it
        rewrites, so a byte-identical result moves nothing at all and a
        make-style pipeline reruns it forever. This ships the commits and
        then copies the mtimes the pipeline produced out of the worktree.

        Fast-forwards where it can. Where a dataset has diverged, git is
        asked to perform the merge in memory first, and it goes ahead only
        if that comes out clean; a conflict is reported and nothing is
        touched.

        Examples::

            # Bring the worktree on branch 'runs' into the current dataset
            datalad worktree-fetch runs

            # By path, showing what would happen first
            datalad worktree-fetch -n /tmp/worktrees/runs
        """

        custom_result_renderer = staticmethod(_render)

        @staticmethod
        def custom_result_summary_renderer(results):
            ui.message(_summary("fetch", results))

        _params_ = dict(
            target=Parameter(
                args=("target",),
                nargs="?",
                doc="""Worktree path or branch name to fetch from (default:
                the working tree this worktree was created from)""",
                constraints=EnsureStr() | EnsureNone(),
            ),
            dataset=Parameter(
                args=("-d", "--dataset"),
                doc="""Checkout to fetch into (default: current directory)""",
                constraints=EnsureStr() | EnsureNone(),
            ),
            dry_run=Parameter(
                args=("-n", "--dry-run"),
                action="store_true",
                doc="""Show what would be done without doing it""",
            ),
            no_mtimes=Parameter(
                args=("--no-mtimes",),
                action="store_true",
                doc="""Don't refresh mtimes from the source afterwards""",
            ),
        )

        @staticmethod
        @eval_results
        def __call__(target=None, dataset=None, dry_run=False,
                     no_mtimes=False):
            from datalad_worktree.fetch import (
                fetch_nested_worktrees,
                resolve_fetch_source,
            )

            main_path = Path(dataset).resolve() if dataset else Path.cwd()
            worktree_root = resolve_fetch_source(target, main_path)

            for report in fetch_nested_worktrees(
                main_path=main_path,
                worktree_path=worktree_root,
                dry_run=dry_run,
                preserve_mtimes=not no_mtimes,
            ):
                yield get_status_dict(
                    action="worktree-fetch",
                    path=str(report.destination),
                    status=_status(report.result),
                    message=report.message,
                    source=str(report.source),
                    dataset_path=report.dataset_path,
                    branch=report.branch,
                    result=report.result.name,
                    dry_run=dry_run,
                    worktree_root=str(worktree_root),
                    type="dataset",
                )

    # ── worktree-exec ────────────────────────────────────────────────────

    @build_doc
    class WorktreeExec(Interface):
        """Run a command in a throwaway worktree, then fetch its commits.

        Creates nested worktrees on a fresh branch inside the git dir, runs
        the command at their root, fetches the commits it made and deletes
        the worktrees. Several can run at once: only creating, fetching and
        deleting take a lock. If the command fails or its commits can't be
        fetched, the worktree is kept and its path logged.

        Examples::

            datalad worktree-exec -- datalad run -o out.dat "make out.dat"
        """

        _params_ = dict(
            dataset=Parameter(
                args=("-d", "--dataset"),
                doc="""Superdataset root (default: current directory)""",
                constraints=EnsureStr() | EnsureNone(),
            ),
            cmd=Parameter(
                args=("cmd",),
                nargs="...",
                metavar="COMMAND",
                doc="""Command to run at the worktree's root""",
            ),
        )

        @staticmethod
        @eval_results
        def __call__(cmd=None, dataset=None):
            from datalad_worktree.exec_cmd import exec_in_worktree

            command = list(cmd or [])
            if command[:1] == ["--"]:
                command = command[1:]
            superds = Path(dataset).resolve() if dataset else Path.cwd()
            if not command:
                yield get_status_dict(
                    action="worktree-exec", path=str(superds), status="error",
                    message="no command given", type="dataset",
                )
                return
            code = exec_in_worktree(superds, command, lambda report: None)
            yield get_status_dict(
                action="worktree-exec",
                path=str(superds),
                status="ok" if code == 0 else "error",
                message=f"exit code {code}",
                type="dataset",
            )

except ImportError:
    logger.debug(
        "DataLad not available; datalad worktree commands not registered"
    )

    class _Unavailable:
        """Placeholder when DataLad is not installed."""
        def __call__(self, *args, **kwargs):
            raise RuntimeError(
                "DataLad is not installed. Use the standalone CLI: worktree"
            )

    WorktreeAdd = WorktreeList = WorktreeDelete = WorktreeFetch = _Unavailable
    WorktreeExec = _Unavailable
