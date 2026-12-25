# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""compat.yml: the commit under test against its upstreams' releases."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from conftest import parse_all, write_repo

from ci_infrastructure import check_ci_approval, check_ci_credentials
from ci_infrastructure.compat_yml import compat_cron, render_compat_workflow

_BUILD = """
[matrix.build]
triggers = ["upstream-change", "rebuild-request"]
defaults.job-script = "./.ci/build.sh.j2"
[[matrix.build.include]]
runs-on = "ubuntu-latest"
platform = "linux"

[matrix.test]
needs = ["build"]
publishes = false
defaults.job-script = "./.ci/test.sh.j2"
[[matrix.test.include]]
runs-on = "ubuntu-latest"
platform = "linux"
"""


def _repos(tmp_path: Path, versions: str | None) -> dict[str, Any]:
    write_repo(
        tmp_path,
        "up",
        '[package]\nname = "up"\nrepo = "org/up"\nvisibility = "public"\ncompiler-inputs = []\n'
        'ci-schedule = "10 1 * * *"\n' + _BUILD,
    )
    dep = '[[deps]]\nrepo = "org/up"\npackage = "up"\nref = "main"\n'
    if versions is not None:
        dep += f'versions = "{versions}"\n'
    write_repo(
        tmp_path,
        "top",
        '[package]\nname = "top"\nrepo = "org/top"\nvisibility = "public"\ncompiler-inputs = []\n' + dep + _BUILD,
    )
    return {m.repo: m for m in parse_all(tmp_path)}


def _doc(tmp_path: Path) -> dict[Any, Any]:
    by_repo = _repos(tmp_path, ">=1.0,<2")
    out = render_compat_workflow(by_repo["org/top"], by_repo)
    assert out is not None
    path = tmp_path / "top" / ".github" / "workflows" / "compat.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(out)
    doc: dict[Any, Any] = yaml.safe_load(out)
    return doc


def test_without_versions_there_is_no_compat_workflow(tmp_path: Path) -> None:
    by_repo = _repos(tmp_path, None)
    assert render_compat_workflow(by_repo["org/top"], by_repo) is None


def test_each_strategy_resolves_builds_and_reports_on_its_own(tmp_path: Path) -> None:
    jobs = _doc(tmp_path)["jobs"]
    for s in ("highest", "lowest"):
        resolve = jobs[f"resolve-{s}"]["steps"][2]
        assert resolve["uses"] == "ecmwf/ci-infrastructure/actions/resolve-deps@main"
        assert resolve["with"]["strategy"] == s
        assert resolve["with"]["matrix"] == "build"  # test needs this run's build: not a compat leg
        build = jobs[f"build-{s}"]
        assert build["needs"] == ["ci-approval", f"resolve-{s}", f"rebuild-producers-{s}"]
        assert "publish-artifact" not in str(build["steps"])
        result = jobs[f"compat-{s}"]
        assert result["steps"][0]["with"]["context"] == f"compat/{s}"
        assert result["if"].startswith("always() && (")
    assert "test-highest" not in jobs
    assert "if" not in jobs["resolve-highest"]
    assert jobs["resolve-lowest"]["if"] == "github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'"


def test_compat_runs_on_pushes_pull_requests_and_after_the_nightly(tmp_path: Path) -> None:
    doc = _doc(tmp_path)
    on = doc[True]
    assert set(on) == {"push", "pull_request", "workflow_dispatch", "schedule"}
    # ci.yml runs 15 minutes after up's 1:10; compat 30 after that.
    assert on["schedule"] == [{"cron": "55 1 * * *"}]


def test_compat_passes_the_workflow_checks(tmp_path: Path) -> None:
    _doc(tmp_path)
    workflow = tmp_path / "top" / ".github" / "workflows" / "compat.yml"
    assert check_ci_credentials.check(workflow) == []
    assert check_ci_approval.main([str(workflow)]) == 0


def test_the_nightly_offset_wraps_midnight() -> None:
    assert compat_cron("45 23 * * 1-5") == "15 0 * * 1-5"
    assert compat_cron(None) is None
