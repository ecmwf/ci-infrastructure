# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""pick-ref's `run:` body, executed with a stub `gh` on PATH."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from conftest import REPO_ROOT, action_run_body, stub_gh

FALLBACK = "develop"


def _run(tmp_path: Path, branch: str, *, open_prs: int | None, on: str = "") -> tuple[str, list[str]]:
    gh_log = tmp_path / "gh-calls.log"
    reply = "exit 1" if open_prs is None else f"echo {open_prs}"
    if on:
        reply = f'case "$*" in *"head=ecmwf:{on} "*) {reply} ;; *) echo 0 ;; esac'
    bindir = stub_gh(tmp_path, f'echo "$*" >> {gh_log}\n{reply}')

    outputs = tmp_path / "outputs.txt"
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "GITHUB_ACTION_PATH": str(REPO_ROOT / "actions" / "pick-ref"),
        "GITHUB_OUTPUT": str(outputs),
        "REPO": "ecmwf/eckit",
        "TRY_BRANCH": branch,
        "FALLBACK_REF": FALLBACK,
    }
    proc = subprocess.run(
        ["bash", "-c", action_run_body("pick-ref")], env=env, capture_output=True, text=True, check=False
    )
    if open_prs is None:
        assert proc.returncode == 1
        assert "pull-requests:read" in proc.stderr
        return "", []
    assert proc.returncode == 0, proc.stderr
    (ref,) = (line.removeprefix("ref=") for line in outputs.read_text().splitlines())
    calls = gh_log.read_text().splitlines() if gh_log.exists() else []
    return ref, calls


@pytest.mark.parametrize(
    "branch",
    [
        "master",
        "develop",
        "try-new-CI",
        "feature-sync/foo",
        "features/foo",
        "sync-branch/foo",
        "feature/foo",
        "sync",
        "",
    ],
)
def test_a_non_sync_branch_is_never_probed(tmp_path: Path, branch: str) -> None:
    assert _run(tmp_path, branch, open_prs=1) == (FALLBACK, [])


@pytest.mark.parametrize("branch", ["sync/foo", "sync/foo/bar"])
def test_a_sync_branch_is_used_where_it_has_an_open_pr(tmp_path: Path, branch: str) -> None:
    ref, calls = _run(tmp_path, branch, open_prs=1)
    assert ref == branch
    assert calls == [f"api -X GET repos/ecmwf/eckit/pulls -f state=open -f head=ecmwf:{branch} --jq length"]


def test_the_closest_parent_with_an_open_pr_is_used(tmp_path: Path) -> None:
    ref, calls = _run(tmp_path, "sync/foo/bar/baz", open_prs=1, on="sync/foo")
    assert ref == "sync/foo"
    assert len(calls) == 3


def test_a_sync_branch_without_open_pr_falls_back(tmp_path: Path) -> None:
    ref, calls = _run(tmp_path, "sync/foo", open_prs=0)
    assert ref == FALLBACK
    assert len(calls) == 1


def test_unreadable_pull_requests_fail(tmp_path: Path) -> None:
    _run(tmp_path, "sync/foo", open_prs=None)
