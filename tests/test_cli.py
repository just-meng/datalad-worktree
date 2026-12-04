"""Tests for the CLI entry point."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from datalad_worktree.cli import _Colors, _render_report, main
from datalad_worktree.core import WorktreeReport, WorktreeResult


class TestRenderReport:
    """
    Every outcome is rendered, so no result is silently dropped.

    A new ``WorktreeResult`` that ``_render_report`` forgets prints nothing,
    which is how a failure would go unreported. Failures go to stderr, the
    rest to stdout. STARTING is a progress marker, shown only on a TTY.
    """

    @pytest.mark.parametrize(
        "result", [r for r in WorktreeResult if r != WorktreeResult.STARTING],
        ids=lambda r: r.name,
    )
    def test_every_result_names_the_dataset(self, result, capsys):
        _Colors.disable()
        _render_report(WorktreeReport(
            dataset_path="sub-01", source=Path("/src/sub-01"),
            destination=Path("/dst/sub-01"), result=result,
            branch="feat/x", message="why",
        ))

        out, err = capsys.readouterr()
        shown, silent = (err, out) if result == WorktreeResult.FAILED else (out, err)
        assert "sub-01" in shown
        assert silent == ""


    @pytest.mark.parametrize("tty", [True, False])
    def test_progress_names_the_step(self, tty, monkeypatch, capsys):
        _Colors.disable()
        monkeypatch.setattr("sys.stdout.isatty", lambda: tty)
        _render_report(WorktreeReport(
            dataset_path="sub-01", source=Path("/src/sub-01"),
            destination=Path("/dst/sub-01"), result=WorktreeResult.STARTING,
            branch="feat/x", message="deleting",
        ))

        out = capsys.readouterr().out
        assert out == ("  ...  deleting sub-01\r" if tty else "")


def test_python_m_passes_the_exit_code_on(superds: dict):
    """
    `python -m datalad_worktree`, which the Snakemake executor runs, exits
    with what the command returns. It exited 0 whatever happened, so a job
    whose command failed was reported a success, and on a rerun its stale
    output was accepted.
    """
    result = subprocess.run(
        [sys.executable, "-m", "datalad_worktree", "exec",
         "-d", str(superds["super"]), "--", "sh", "-c", "exit 3"],
        capture_output=True, text=True, check=False,
    )

    assert result.returncode == 3, result.stderr


class TestMainCLI:
    def test_bare_invocation_lists(self, superds: dict, monkeypatch, capsys):
        """`worktree` with no subcommand behaves like `worktree list`."""
        main([
            "add",
            "-d", str(superds["super"]),
            "feat/bare", str(superds["wt_location"] / "bare-test"),
        ])
        capsys.readouterr()

        monkeypatch.chdir(superds["super"])
        exit_code = main([])
        out = capsys.readouterr().out
        assert exit_code == 0
        assert "feat/bare" in out

