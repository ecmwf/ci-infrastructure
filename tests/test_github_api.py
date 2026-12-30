# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""probe_workflow_runs, make_artifact_name and resolve_reuse_matrix, against canned REST payloads."""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any, Final

import pytest
from conftest import write_repo

from ci_infrastructure import _github_api
from ci_infrastructure._github_api import (
    ManifestSchemaError,
    WorkflowRuns,
    make_artifact_name,
    probe_workflow_runs,
    resolve_reuse_matrix,
    template_version_for_lane,
)
from ci_infrastructure.generate_downstream_ci import parse_manifest as generator_parse
from ci_infrastructure.resolve_deps import parse_manifest as resolver_parse

CI: Final = ".github/workflows/ci.yml"
RUNNING: Final = {"path": CI, "status": "in_progress", "html_url": "https://gh/run/1"}
QUEUED: Final = {"path": CI, "status": "queued", "html_url": "https://gh/run/2"}
OK: Final = {"path": CI, "status": "completed", "conclusion": "success"}
FAILED: Final = {"path": CI, "status": "completed", "conclusion": "failure"}
CANCELLED: Final = {"path": CI, "status": "completed", "conclusion": "cancelled"}


def _payload(monkeypatch: pytest.MonkeyPatch, data: Any) -> None:
    """Stub only the HTTP boundary; all parsing under test runs for real."""
    monkeypatch.setattr(_github_api, "gh_api_rest", lambda path, token: data)


@pytest.mark.parametrize("data", [{"workflow_runs": []}, {}, None], ids=["no-runs", "no-key", "api-failed"])
def test_nothing_to_report_is_none(monkeypatch: pytest.MonkeyPatch, data: Any) -> None:
    _payload(monkeypatch, data)
    runs = probe_workflow_runs("o/r", "a" * 40, None)
    assert (runs.state, runs.conclusion) == ("none", None)


def test_only_build_workflows_count(monkeypatch: pytest.MonkeyPatch) -> None:
    stuck_legacy = {**QUEUED, "path": ".github/workflows/old-ci.yml"}
    trigger = {**OK, "path": ".github/workflows/cross-repo-trigger-hpc-atos.yml@refs/heads/x"}
    _payload(monkeypatch, {"workflow_runs": [stuck_legacy, trigger]})
    assert probe_workflow_runs("o/r", "a" * 40, None) == WorkflowRuns("completed", conclusion="success")
    _payload(monkeypatch, {"workflow_runs": [stuck_legacy]})
    assert probe_workflow_runs("o/r", "a" * 40, None).state == "none"


def test_in_progress_run_reports_detail_and_url(monkeypatch: pytest.MonkeyPatch) -> None:
    _payload(monkeypatch, {"workflow_runs": [OK, RUNNING]})
    runs = probe_workflow_runs("o/r", "a" * 40, None)
    assert runs.state == "running"
    assert runs.in_flight
    assert runs.detail == "in_progress"
    assert runs.url == "https://gh/run/1"
    assert runs.conclusion is None


def test_every_in_progress_run_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _payload(monkeypatch, {"workflow_runs": [{**RUNNING, "id": 7}, {**OK, "id": 6}, {**QUEUED, "id": 8}]})
    assert probe_workflow_runs("o/r", "a" * 40, None).run_ids == (7, 8)


def test_queued_counts_as_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    _payload(monkeypatch, {"workflow_runs": [QUEUED]})
    assert probe_workflow_runs("o/r", "a" * 40, None).detail == "queued"


def test_in_progress_beats_a_failed_sibling(monkeypatch: pytest.MonkeyPatch) -> None:
    """The live run may still publish."""
    _payload(monkeypatch, {"workflow_runs": [FAILED, RUNNING]})
    assert probe_workflow_runs("o/r", "a" * 40, None).state == "running"


def test_all_succeeded_is_success(monkeypatch: pytest.MonkeyPatch) -> None:
    _payload(monkeypatch, {"workflow_runs": [OK, OK]})
    assert probe_workflow_runs("o/r", "a" * 40, None) == WorkflowRuns("completed", conclusion="success")


@pytest.mark.parametrize("bad", [FAILED, CANCELLED, {**OK, "conclusion": "timed_out"}])
def test_any_unsuccessful_conclusion_is_failure(monkeypatch: pytest.MonkeyPatch, bad: dict[str, str]) -> None:
    _payload(monkeypatch, {"workflow_runs": [OK, bad]})
    runs = probe_workflow_runs("o/r", "a" * 40, None)
    assert (runs.state, runs.conclusion) == ("completed", "failure")
    assert not runs.in_flight


def test_non_dict_entries_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    _payload(monkeypatch, {"workflow_runs": ["nonsense", None, OK]})
    assert probe_workflow_runs("o/r", "a" * 40, None).conclusion == "success"


def test_completed_links_the_newest_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    runs = [{**OK, "html_url": "https://gh/run/3"}, {**FAILED, "html_url": "https://gh/run/2"}, {**FAILED}]
    _payload(monkeypatch, {"workflow_runs": runs})
    assert probe_workflow_runs("o/r", "a" * 40, None).url == "https://gh/run/2"
    _payload(monkeypatch, {"workflow_runs": runs[:1]})
    assert probe_workflow_runs("o/r", "a" * 40, None).url == "https://gh/run/3"


def test_completed_links_this_runs_own_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    other = {**FAILED, "html_url": "https://gh/run/9", "display_title": "Cross-repo trigger (o/c@b) [resolve-7-1-ab]"}
    ours = {**FAILED, "html_url": "https://gh/run/8", "display_title": "Cross-repo trigger (o/c@b) [resolve-42-1-cd]"}
    _payload(monkeypatch, {"workflow_runs": [other, ours]})
    assert probe_workflow_runs("o/r", "a" * 40, None).url == "https://gh/run/8"


#: The artifact name is the cache key, so its format is pinned literally.
SHA: Final = "a" * 40


def test_artifact_name_full_shape() -> None:
    assert make_artifact_name("pkg", SHA, "abc12345", "ubuntu-24.04", "clang++-18", "Release", "3.12", "moments") == (
        f"pkg-{SHA}-abc12345-ubuntu-24.04-clang++-18-py3.12-Release-opts.moments"
    )


@pytest.mark.parametrize(
    ("deps_hash8", "compiler", "python_version", "expected"),
    [
        (None, None, None, f"pkg-{SHA}-ubuntu-24.04-Release"),
        ("abc12345", None, None, f"pkg-{SHA}-abc12345-ubuntu-24.04-Release"),
        (None, "clang++-18", None, f"pkg-{SHA}-ubuntu-24.04-clang++-18-Release"),
        (None, None, "3.11", f"pkg-{SHA}-ubuntu-24.04-py3.11-Release"),
    ],
)
def test_absent_segments_are_dropped_not_blanked(
    deps_hash8: str | None, compiler: str | None, python_version: str | None, expected: str
) -> None:
    assert make_artifact_name("pkg", SHA, deps_hash8, "ubuntu-24.04", compiler, "Release", python_version) == expected


def test_template_version_follows_the_build_type() -> None:
    assert (
        make_artifact_name("pkg", SHA, None, "hpc-atos-gnu", "g++-8", "Release", None, "moments", template_version=2)
        == f"pkg-{SHA}-hpc-atos-gnu-g++-8-Release-hpcv2-opts.moments"
    )
    assert make_artifact_name("pkg", SHA, None, "hpc-atos-gnu", None, "Release", None, template_version=0) == (
        f"pkg-{SHA}-hpc-atos-gnu-Release"
    )


def test_only_the_hpc_lane_carries_the_template_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_github_api, "HPC_TEMPLATE_VERSION", 3)
    assert template_version_for_lane("hpc-atos") == 3
    assert template_version_for_lane("runner") == 0


_BLOCKS: dict[str, dict[str, Any]] = {
    "build": {"include": [{"cxx-compiler": "clang++-18"}]},
    "test": {"reuse-matrix": "build"},
    "chained": {"reuse-matrix": "test"},
}


def test_reuse_matrix_inherits_the_target_legs() -> None:
    assert resolve_reuse_matrix("test", None, "build", _BLOCKS) == ({"cxx-compiler": "clang++-18"},)


def test_explicit_include_is_used_verbatim() -> None:
    assert resolve_reuse_matrix("build", [{"a": "1"}], None, _BLOCKS) == ({"a": "1"},)


def test_a_kind_with_neither_has_no_legs() -> None:
    assert resolve_reuse_matrix("bare", None, None, _BLOCKS) == ()


def test_legs_are_copied_not_aliased() -> None:
    legs = resolve_reuse_matrix("test", None, "build", _BLOCKS)
    legs[0]["cxx-compiler"] = "mutated"
    assert _BLOCKS["build"]["include"][0] == {"cxx-compiler": "clang++-18"}


@pytest.mark.parametrize(
    ("kind", "include", "reuse", "expected"),
    [
        ("test", [{"a": "1"}], "build", "both"),
        ("t", None, "nope", "does not exist"),
        ("chained", None, "test", "chained reuse is not supported"),
        ("bad", "not-a-list", None, "must be an array of tables"),
    ],
)
def test_reuse_matrix_rejections(kind: str, include: Any, reuse: Any, expected: str) -> None:
    with pytest.raises(ManifestSchemaError, match=expected):
        resolve_reuse_matrix(kind, include, reuse, _BLOCKS)


def test_defaults_fill_in_under_each_leg() -> None:
    blocks = {"build": {"defaults": {"build-type": "RelWithDebInfo", "ntasks": 2}}}
    legs = resolve_reuse_matrix("build", [{"a": "1"}, {"a": "2", "ntasks": 4}], None, blocks)
    assert legs == (
        {"build-type": "RelWithDebInfo", "ntasks": 2, "a": "1"},
        {"build-type": "RelWithDebInfo", "ntasks": 4, "a": "2"},
    )


def test_reuse_takes_the_target_defaults_then_its_own() -> None:
    blocks: dict[str, dict[str, Any]] = {
        "build": {"include": [{"a": "1"}], "defaults": {"build-type": "Release", "tests": True}},
        "test": {"reuse-matrix": "build", "defaults": {"build-type": "Debug", "extra": "x"}},
    }
    assert resolve_reuse_matrix("test", None, "build", blocks) == (
        {"extra": "x", "build-type": "Release", "tests": True, "a": "1"},
    )


def test_defaults_must_be_a_table() -> None:
    with pytest.raises(ManifestSchemaError, match=r"\[matrix.build.defaults\] must be a table"):
        resolve_reuse_matrix("build", [{"a": "1"}], None, {"build": {"defaults": "x"}})


def test_generator_and_resolver_expand_reuse_matrix_identically(tmp_path: Path) -> None:
    body = textwrap.dedent("""
        [package]
        visibility = "private"
        name = "a"
        prefix = "a"
        repo = "org/a"
        compiler-inputs = ["cxx-compiler"]

        [matrix.build]
        triggers = ["rebuild-request"]

        [matrix.test]
        reuse-matrix = "build"
        triggers = ["upstream-change"]
        defaults.job-script = "./.ci/build.sh"
        publishes = false

        [matrix.build.defaults]
        build-type = "Release"
        job-script = "./.ci/build.sh"

        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        cxx-compiler = "clang++-18"
        platform = "ubuntu-24.04"
    """)
    manifest_path = write_repo(tmp_path, "a", body)

    generated = generator_parse(manifest_path)
    resolved = resolver_parse(manifest_path.read_text())

    for kind in ("build", "test"):
        assert [dict(leg) for leg in generated.matrices[kind].legs] == resolved.matrix[kind]
    assert resolved.matrix["test"] == resolved.matrix["build"] != []
    assert resolved.matrix["build"][0]["build-type"] == "Release"


def _layer(
    monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any] | None
) -> dict[tuple[str, str], tuple[str | None, str | None]]:
    monkeypatch.setattr(_github_api, "gh_api_graphql", lambda query, token: reply)
    return _github_api.fetch_manifests_layer([("o/up", "main")], ["sync/x/y", "sync/x"], None, ".ci/manifest.toml")


def _open_prs(count: int | None) -> dict[str, Any]:
    return {"ref": None if count is None else {"associatedPullRequests": {"totalCount": count}}}


@pytest.mark.parametrize(
    ("exact", "parent", "expected"),
    [(1, None, "sync/x/y"), (None, 1, "sync/x"), (0, None, None), (None, 0, None), (None, None, None)],
)
def test_the_closest_companion_branch_with_an_open_pr_counts(
    monkeypatch: pytest.MonkeyPatch, exact: int | None, parent: int | None, expected: str | None
) -> None:
    reply = {"data": {"m_o_up_main": {"object": None}, "s0_o_up": _open_prs(exact), "s1_o_up": _open_prs(parent)}}
    assert _layer(monkeypatch, reply) == {("o/up", "main"): (None, expected)}


@pytest.mark.parametrize(
    "reply", [None, {"data": {"m_o_up_main": {"object": None}, "s0_o_up": {"ref": {"associatedPullRequests": None}}}}]
)
def test_unreadable_pull_requests_fail(monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any] | None) -> None:
    with pytest.raises(RuntimeError, match="pull-requests:read"):
        _layer(monkeypatch, reply)
