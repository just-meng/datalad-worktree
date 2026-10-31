"""
Command-line interface for datalad-worktree.

Can be invoked as:
  - ``worktree add <branch> <worktree-path>``
  - ``worktree`` or ``worktree list``
  - ``worktree delete <path-or-branch>``
  - ``worktree fetch [path-or-branch]``
  - ``worktree <branch>`` (print that worktree's path)
  - ``python -m datalad_worktree ...``
"""

from __future__ import annotations

import sys
from pathlib import Path

from datalad_worktree.core import SKIPPED_RESULTS, WorktreeReport, WorktreeResult

# ─── ANSI colors ─────────────────────────────────────────────────────────────


class _Colors:
    # Pastel 256-colour tones at matching brightness, so no label
    # outweighs another. Green for what adds to the worktree tree
    # (create, fetch), pink for what removes from it (delete), so a
    # replace reads as teardown then rebuild at a glance. Cyan for the
    # bookkeeping steps that follow (config, mtimes), yellow for skips.
    # None of them are bold: "1;" is the bold attribute, and emphasising
    # a skip over a creation gets the hierarchy backwards.
    RED = "\033[0;31m"
    GREEN = "\033[38;5;78m"
    YELLOW = "\033[38;5;222m"
    CYAN = "\033[38;5;80m"
    PINK = "\033[38;5;211m"
    DIM = "\033[2m"
    NC = "\033[0m"

    @classmethod
    def disable(cls):
        cls.RED = cls.GREEN = cls.YELLOW = cls.CYAN = cls.PINK = cls.DIM = cls.NC = ""


C = _Colors


# ─── Rendering ───────────────────────────────────────────────────────────────


# How each result reads: (verb, colour, whether the destination is shown).
_STYLE: dict[WorktreeResult, tuple[str, str, bool]] = {
    WorktreeResult.CREATED: ("create", "green", True),
    WorktreeResult.FETCHED: ("fetch", "green", False),
    WorktreeResult.DELETED: ("delete", "pink", True),
    WorktreeResult.DELETED_BRANCH: ("delete", "pink", False),
    # Shared by add, fetch and delete: the message carries the verb.
    WorktreeResult.SKIPPED_DRY_RUN: ("dry-run", "cyan", True),
    WorktreeResult.CONFIGURED: ("config", "cyan", False),
    WorktreeResult.MTIMES_SYNCED: ("mtimes", "cyan", False),
    # Yellow, not cyan: the step succeeded, but the source dataset needs
    # fixing, and the message says how.
    WorktreeResult.ANNEX_REPAIRED: ("annex", "yellow", False),
    WorktreeResult.FAILED: ("error", "red", False),
    **{r: ("skip", "yellow", False)
       for r in SKIPPED_RESULTS - {WorktreeResult.SKIPPED_DRY_RUN}},
}


def describe(report: WorktreeReport) -> tuple[str, str, str, str]:
    """
    ``(verb, colour, text, note)`` for one report, for both front-ends.

    The note is the part shown dimmed, after the text. Not defined for
    STARTING, which each front-end shows its own way.
    """
    verb, colour, show_destination = _STYLE[report.result]
    text = report.dataset_path
    if show_destination:
        text += f" -> {report.destination}"
    note = f"({report.message})" if report.message else ""
    if report.result == WorktreeResult.DELETED_BRANCH:
        text += f" branch '{report.branch}'"
        note = "(--keep-branch keeps it)"
    elif report.result == WorktreeResult.FAILED:
        text, note = f"{text}: {report.message}", ""
    elif report.result == WorktreeResult.ANNEX_REPAIRED and note:
        text, note = f"{text} {note}", ""  # the message is the instruction
    return verb, colour, text, note


def _render_report(report: WorktreeReport) -> None:
    """Render a single worktree report to stdout, or a failure to stderr."""
    is_tty = sys.stdout.isatty()
    if report.result == WorktreeResult.STARTING:
        if is_tty:  # an overwritable progress line, and nothing at all otherwise
            print(f"{C.DIM}  ...  {report.dataset_path}{C.NC}", end="\r", flush=True)
        return

    if is_tty:
        print("\033[2K", end="")  # clear the progress line
    verb, colour, text, note = describe(report)
    pad = " " * max(1, 7 - len(verb))  # aligns the labels
    note = f" {C.DIM}{note}{C.NC}" if note else ""
    failed = report.result == WorktreeResult.FAILED
    print(f"{getattr(C, colour.upper())}{verb}{C.NC}{pad}{text}{note}",
          file=sys.stderr if failed else sys.stdout)


def summary(
    command: str, reports: list[WorktreeReport], dry_run: bool, where: Path | None,
) -> str:
    """
    The closing line of ``add``, ``delete`` or ``fetch``, for both front-ends.

    Counts worktrees, so a dry run's "would replace" and "would delete branch"
    reports, which describe a worktree already counted, are left out.
    """
    def count(*results: WorktreeResult, message: str | None = None) -> int:
        return sum(r.result in results and message in (None, r.message) for r in reports)

    if command == "fetch":
        return (f"{count(WorktreeResult.FETCHED)} fetched, "
                f"{count(WorktreeResult.FAILED)} failed from {where}")

    if command == "add":
        verb, done = "created", WorktreeResult.CREATED
        skips = (WorktreeResult.SKIPPED_NOT_INSTALLED, WorktreeResult.SKIPPED_NOT_GIT_REPO)
    else:
        verb, done = "deleted", WorktreeResult.DELETED
        skips = (WorktreeResult.SKIPPED_NO_WORKTREE,)
    if dry_run:
        line = f"{count(WorktreeResult.SKIPPED_DRY_RUN, message=f'would {verb[:-1]}')} " \
               f"would be {verb}"
    else:
        line = f"{count(done)} {verb}"
    if skipped := count(*skips):
        line += f", {skipped} skipped"
    return line + (f" at {where}" if where else "")


# ─── Parser ──────────────────────────────────────────────────────────────────


def build_parser():
    import argparse

    parser = argparse.ArgumentParser(
        prog="worktree",
        description="Manage nested git worktrees for DataLad dataset hierarchies.",
        epilog="worktree <branch> prints the path of the worktree on <branch>, "
               "in the innermost repo around the current directory, "
               "e.g. cd (worktree runs).",
    )
    sub = parser.add_subparsers(dest="command")

    # ── add ──────────────────────────────────────────────────────────────
    add_p = sub.add_parser(
        "add",
        help="create nested worktrees for all datasets",
    )
    add_p.add_argument(
        "branch",
        help="branch name to create/checkout in every worktree",
    )
    add_p.add_argument(
        "worktree_path", type=Path,
        help="path for the superdataset worktree",
    )
    add_p.add_argument(
        "-n", "--dry-run", action="store_true", default=False,
        help="show what would be done without doing it",
    )
    # A worktree already at the destination is replaced by default (issue
    # #28): worktrees are ephemeral, and keeping one that is merged or behind
    # buys nothing but stale mtimes. -f is only needed to discard work.
    add_p.add_argument(
        "-f", "--force", action="store_true", default=False,
        help="replace an existing worktree even if it holds commits the main "
             "checkout lacks, discarding them (default: replace only when "
             "there is nothing to lose)",
    )
    # One flag, not two (issue #29): "follow the parent" is the behaviour, and
    # the optional commit is which state of the parent to follow. Bare, it
    # follows the superdataset as it is now; with a commit, the whole hierarchy
    # mirrors the project as that commit recorded it.
    add_p.add_argument(
        "--follow-parent", nargs="?", const="HEAD", default=None,
        metavar="<commit>",
        help="take each subdataset's state from the commit its parent records "
             "instead of from the branch name; with a commit, put the "
             "superdataset there too and mirror that whole state",
    )
    add_p.add_argument(
        "--no-bindpaths", action="store_true", default=False,
        help="don't configure container bind mounts for datalad containers-run",
    )
    add_p.add_argument(
        "--no-mtimes", action="store_true", default=False,
        help="don't copy file mtimes from the source working trees",
    )
    add_p.add_argument(
        "-d", "--dataset", type=Path, default=None,
        help="path to the superdataset root (default: current directory)",
    )

    # ── list ─────────────────────────────────────────────────────────────
    list_p = sub.add_parser(
        "list",
        help="list all worktrees for all datasets in the hierarchy",
    )
    list_p.add_argument(
        "-d", "--dataset", type=Path, default=None,
        help="path to the superdataset root (default: current directory)",
    )

    # ── fetch ────────────────────────────────────────────────────────────
    fetch_p = sub.add_parser(
        "fetch",
        help="bring a worktree's commits into this checkout, mtimes included",
    )
    # Same target shape as delete: a path or a branch name.
    fetch_p.add_argument(
        "target", nargs="?", default=None,
        help="worktree path or branch name to fetch from (default: the "
             "working tree this worktree was created from)",
    )
    fetch_p.add_argument(
        "-n", "--dry-run", action="store_true", default=False,
        help="show what would be done without doing it",
    )
    fetch_p.add_argument(
        "--no-mtimes", action="store_true", default=False,
        help="don't refresh mtimes from the source afterwards",
    )
    fetch_p.add_argument(
        "-d", "--dataset", type=Path, default=None,
        help="path to the checkout to fetch into (default: current directory)",
    )

    # ── delete ───────────────────────────────────────────────────────────
    del_p = sub.add_parser(
        "delete",
        help="delete nested worktrees by path or branch name",
    )
    del_p.add_argument(
        "target",
        help="worktree path or branch name to delete",
    )
    del_p.add_argument(
        "-n", "--dry-run", action="store_true", default=False,
        help="show what would be deleted, and what would be refused",
    )
    del_p.add_argument(
        "--keep-branch", action="store_true", default=False,
        help="keep the branch, and with it any commits the main checkout "
             "lacks (default: delete it)",
    )
    del_p.add_argument(
        "-f", "--force", action="store_true", default=False,
        help="delete despite commits the main checkout lacks, discarding "
             "them",
    )
    del_p.add_argument(
        "-d", "--dataset", type=Path, default=None,
        help="path to the superdataset root (default: current directory)",
    )

    return parser


# ─── Subcommand handlers ────────────────────────────────────────────────────


def _cmd_add(args) -> int:
    from datalad_worktree.add import create_nested_worktrees

    superds_path = (args.dataset or Path.cwd()).resolve()
    worktree_path = args.worktree_path.resolve()

    try:
        reports: list[WorktreeReport] = []
        for report in create_nested_worktrees(
            superds_path=superds_path,
            worktree_path=worktree_path,
            branch=args.branch,
            discard_unmerged=args.force,
            follow_parent=args.follow_parent is not None,
            at_commit=(None if args.follow_parent in (None, "HEAD")
                       else args.follow_parent),
            dry_run=args.dry_run,
            configure_containers=not args.no_bindpaths,
            preserve_mtimes=not args.no_mtimes,
        ):
            _render_report(report)
            if report.result == WorktreeResult.STARTING:
                continue  # progress indicator, not a final result
            reports.append(report)
    except ValueError as e:
        print(f"{C.RED}error{C.NC}  {e}", file=sys.stderr)
        return 1

    print(f"\n{summary('add', reports, args.dry_run, worktree_path)}")
    return 1 if any(r.result == WorktreeResult.FAILED for r in reports) else 0


def _cmd_fetch(args) -> int:
    from datalad_worktree.fetch import fetch_nested_worktrees, resolve_fetch_source

    main_path = (args.dataset or Path.cwd()).resolve()

    reports: list[WorktreeReport] = []
    try:
        worktree_path = resolve_fetch_source(args.target, main_path)
        for report in fetch_nested_worktrees(
            main_path=main_path,
            worktree_path=worktree_path,
            dry_run=args.dry_run,
            preserve_mtimes=not args.no_mtimes,
        ):
            _render_report(report)
            reports.append(report)
    except ValueError as e:
        print(f"{C.RED}error{C.NC}  {e}", file=sys.stderr)
        return 1

    print(f"\n{summary('fetch', reports, args.dry_run, worktree_path)}")
    return 1 if any(r.result == WorktreeResult.FAILED for r in reports) else 0


def _cmd_list(args) -> int:
    from datalad_worktree.list_cmd import (
        DETACHED_LABEL,
        annotation,
        branch_order,
        column_width,
        group_by_branch,
        list_nested_worktrees,
    )

    superds_path = (args.dataset or Path.cwd()).resolve()

    try:
        results = list_nested_worktrees(superds_path)
    except ValueError as e:
        print(f"{C.RED}error{C.NC}  {e}", file=sys.stderr)
        return 1

    # Only consider datasets that have extra worktrees
    datasets_with_extras = [
        ds_wt for ds_wt in results
        if sum(1 for w in ds_wt.worktrees if not w.bare) > 1
    ]
    if not datasets_with_extras:
        return 0

    entries = (
        (
            ds_wt.dataset_path,
            wt.path,
            wt.branch or DETACHED_LABEL,
            wt.path.resolve() == ds_wt.source.resolve(),
        )
        for ds_wt in datasets_with_extras
        for wt in ds_wt.worktrees
        if not wt.bare
    )
    main_group, branch_groups, super_branch = group_by_branch(entries)
    col_width = column_width(main_group, branch_groups)

    # Print main worktrees group
    if main_group:
        header = super_branch or "(unknown)"
        print(f"{C.GREEN}{header}{C.NC}")
        for ds_path, wt_path, branch in main_group:
            note = annotation(branch, super_branch)
            suffix = f"{C.DIM}{note}{C.NC}" if note else ""
            print(f"  {ds_path:<{col_width}}{wt_path}{suffix}")

    # Print extra branch groups
    for heading in branch_order(branch_groups):
        print(f"{C.GREEN}{heading}{C.NC}")
        for ds_path, wt_path, branch in branch_groups[heading]:
            note = annotation(branch, heading)
            suffix = f"{C.DIM}{note}{C.NC}" if note else ""
            print(f"  {ds_path:<{col_width}}{wt_path}{suffix}")

    return 0


def _cmd_delete(args) -> int:
    from datalad_worktree.delete import delete_nested_worktrees

    superds_path = (args.dataset or Path.cwd()).resolve()

    try:
        reports: list[WorktreeReport] = []
        for report in delete_nested_worktrees(
            superds_path=superds_path,
            target=args.target,
            delete_branch=not args.keep_branch,
            force=args.force,
            dry_run=args.dry_run,
        ):
            reports.append(report)
            _render_report(report)
    except ValueError as e:
        print(f"{C.RED}error{C.NC}  {e}", file=sys.stderr)
        return 1

    print(f"\n{summary('delete', reports, args.dry_run, None)}")
    return 1 if any(r.result == WorktreeResult.FAILED for r in reports) else 0


def _cmd_path(branch: str) -> int:
    from datalad_worktree.path_cmd import find_worktree_path

    # Only the path goes to stdout, so `cd (worktree runs)` gets nothing
    # else; the error goes to stderr with a non-zero exit.
    try:
        print(find_worktree_path(branch, Path.cwd()))
    except ValueError as e:
        print(f"{C.RED}error{C.NC}  {e}", file=sys.stderr)
        return 1
    return 0


# ─── Main ────────────────────────────────────────────────────────────────────

SUBCOMMANDS = frozenset({"add", "list", "fetch", "delete"})


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]

    if not sys.stdout.isatty():
        _Colors.disable()

    # `worktree <branch>`: a lone word that names no subcommand is a branch.
    # A branch named like a subcommand runs that subcommand instead.
    if len(argv) == 1 and not argv[0].startswith("-") and argv[0] not in SUBCOMMANDS:
        return _cmd_path(argv[0])

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        args.dataset = None
        return _cmd_list(args)

    if args.command == "add":
        return _cmd_add(args)
    elif args.command == "list":
        return _cmd_list(args)
    elif args.command == "delete":
        return _cmd_delete(args)
    elif args.command == "fetch":
        return _cmd_fetch(args)

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
