"""
What add may replace and delete may delete.

Only a worktree of the dataset the command runs in, and only when it isn't
part of a superdataset's worktree; add also refuses a branch checked out
anywhere else. Everything else is refused, naming its ground: the path or the
branch. -f only discards unmerged commits, so every case runs with it.

Each case starts from the same layout:

    top    a worktree of the superdataset, on branch 'super'
    sub    a worktree made from sub-01, on branch 'sub'
    plain  an ordinary directory
"""

from __future__ import annotations

from pathlib import Path

import pytest

from datalad_worktree.add import create_nested_worktrees
from datalad_worktree.core import WorktreeResult
from datalad_worktree.delete import delete_nested_worktrees
from tests.conftest import _git

# P: the path is not this dataset's to replace or delete.
PART_OF = "{target} is part of {top}, a worktree of the superdataset {super}"
MAIN = "{target} is this dataset's main checkout"
NOT_OURS = "{target} is not a worktree of this dataset"
# B: the branch is checked out elsewhere.
AT_SUB = "branch '{branch}' is checked out at {sub}"
AT_TOP = "branch '{branch}' is checked out at {top}"
IN_TOP = "branch '{branch}' is checked out in {top}, a worktree of the superdataset {super}"
IN_SUB = ("branch '{branch}' is checked out in {sub}, "
          "a worktree of the superdataset {super}/sub-01")

DATASETS = (".", "sub-01", "sub-01/derivatives", "sub-02")


@pytest.fixture()
def layout(superds: dict) -> dict:
    wt = superds["wt_location"]
    for source, branch, name in [(".", "super", "top"), ("sub-01", "sub", "sub")]:
        reports = list(create_nested_worktrees(
            superds_path=superds["super"] / source, worktree_path=wt / name,
            branch=branch,
        ))
        assert not [r for r in reports if r.result == WorktreeResult.FAILED]
    (wt / "plain").mkdir()
    return {
        "super": superds["super"].resolve(), "wt": wt.resolve(),
        "top": (wt / "top").resolve(), "sub": (wt / "sub").resolve(),
    }


def _path(layout: dict, name: str) -> Path:
    return layout["super"] if name == "S" else layout["wt"] / name


def _branch_of(repo: Path) -> str:
    return _git(repo, "branch", "--show-current").stdout.strip()


def _untouched(layout: dict) -> None:
    for name, branch, datasets in [("top", "super", DATASETS),
                                   ("sub", "sub", (".", "derivatives"))]:
        for rel in datasets:
            assert _branch_of(layout[name] / rel) == branch, (name, rel)


def _check(layout: dict, reports, refused, fields: dict) -> None:
    failed = {r.dataset_path: r.message for r in reports
              if r.result == WorktreeResult.FAILED}
    assert failed == {ds: m.format(**layout, **fields)
                      for ds, m in (refused or {}).items()}
    if refused:
        _untouched(layout)


@pytest.mark.parametrize(("run_in", "branch", "dest", "refused"), [
    pytest.param(".", "new", "new", None, id="1-create"),
    pytest.param(".", "new", "top", None, id="2-replace-own"),
    pytest.param(".", "super", "new", {".": AT_TOP, "sub-01": IN_TOP,
                                       "sub-01/derivatives": IN_TOP,
                                       "sub-02": IN_TOP}, id="3-branch-in-own"),
    pytest.param(".", "sub", "new", {"sub-01": AT_SUB, "sub-01/derivatives": IN_SUB},
                 id="4-branch-of-subdataset-worktree"),
    pytest.param(".", "sub", "top", {"sub-01": AT_SUB, "sub-01/derivatives": IN_SUB},
                 id="5-replace-own-with-taken-branch"),
    pytest.param(".", "new", "top/sub-01", {".": NOT_OURS}, id="6-part-of-own"),
    pytest.param(".", "new", "sub", {".": NOT_OURS}, id="7-subdataset-worktree"),
    pytest.param(".", "new", "plain", {".": NOT_OURS}, id="8-plain-directory"),
    pytest.param(".", "new", "S", {".": MAIN}, id="9-main-checkout"),
    pytest.param("sub-01", "new", "new", None, id="10-create"),
    pytest.param("sub-01", "new", "sub", None, id="11-replace-own"),
    pytest.param("sub-01", "super", "new", {".": IN_TOP, "derivatives": IN_TOP},
                 id="12-branch-in-superdataset-worktree"),
    pytest.param("sub-01", "new", "top/sub-01", {".": PART_OF},
                 id="13-part-of-superdataset-worktree"),
    pytest.param("sub-01", "super", "top/sub-01", {".": PART_OF},
                 id="14-part-of-superdataset-worktree-same-branch"),
])
def test_add(layout: dict, run_in, branch, dest, refused):
    target = _path(layout, dest)

    reports = list(create_nested_worktrees(
        superds_path=layout["super"] / run_in, worktree_path=target,
        branch=branch, discard_unmerged=True,
    ))

    _check(layout, reports, refused, {"branch": branch, "target": target})
    if not refused:
        assert _branch_of(target) == branch


@pytest.mark.parametrize(("run_in", "target", "refused"), [
    pytest.param(".", "top", None, id="15-own-by-path"),
    pytest.param(".", "super", None, id="16-own-by-branch"),
    pytest.param(".", "top/sub-01", {".": NOT_OURS}, id="17-part-of-own"),
    pytest.param(".", "sub", {".": NOT_OURS}, id="18-subdataset-worktree-by-path"),
    pytest.param(".", "branch:sub", {"sub-01": AT_SUB, "sub-01/derivatives": IN_SUB},
                 id="19-subdataset-worktree-by-branch"),
    pytest.param(".", "S", {".": MAIN}, id="20-main-checkout"),
    pytest.param(".", "plain", {".": NOT_OURS}, id="21-plain-directory"),
    pytest.param("sub-01", "sub", None, id="22-own-by-path"),
    pytest.param("sub-01", "branch:sub", None, id="23-own-by-branch"),
    pytest.param("sub-01", "top/sub-01", {".": PART_OF},
                 id="24-part-of-superdataset-worktree"),
    pytest.param("sub-01", "super", {".": IN_TOP, "derivatives": IN_TOP},
                 id="25-branch-in-superdataset-worktree"),
])
def test_delete(layout: dict, run_in, target, refused):
    # A bare name is a path under the worktree location, except 'super',
    # which is a branch; 'branch:' marks a branch that is also a path's name.
    branch = target.removeprefix("branch:")
    if target.startswith("branch:") or target == "super":
        name, gone = branch, layout["top" if branch == "super" else "sub"]
    else:
        name = gone = _path(layout, target)

    reports = list(delete_nested_worktrees(
        superds_path=layout["super"] / run_in, target=str(name), force=True,
    ))

    _check(layout, reports, refused, {"branch": branch, "target": gone})
    if not refused:
        assert not gone.exists()
