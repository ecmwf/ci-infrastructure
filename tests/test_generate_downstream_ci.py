# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for generate_downstream_ci: schema checks, graph validation and rendered workflows."""

from __future__ import annotations

import json
import os
import subprocess
import textwrap
from pathlib import Path
from typing import Any, Final

import pytest
import yaml
from conftest import parse_all, render_single, write_repo

from ci_infrastructure import check_ci_approval, generate_downstream_ci
from ci_infrastructure._errors import CIError
from ci_infrastructure._github_api import EXECUTION_HPC_ATOS, EXECUTION_RUNNER, Execution
from ci_infrastructure.generate_downstream_ci import (
    _START_PINS_SCRIPT,
    GENERATED_WORKFLOWS,
    ORCHESTRATOR_MAX_REUSABLE_WORKFLOWS,
    ORCHESTRATOR_MAX_TOTAL_JOBS,
    PACKAGE_RUNNER,
    PUBLIC_RUNNER,
    SLIM_RUNNER,
    SchemaError,
    _cross_package_deps,
    _fetch_sibling_manifests,
    _local_sibling_layer,
    _run,
    _write_or_check_path,
    compute_transitive_consumers,
    derive_cross_repo_needs,
    parse_manifest,
    parse_manifest_text,
    render_orchestrator_workflow,
    render_sync_branch_workflow,
    render_workflow,
    resolve_consumer_refs,
    transitive_cross_repo_needs,
    validate_graph,
)
from ci_infrastructure.resolve_deps import parse_manifest as resolve_parse_manifest


def _render_orch(tmp_path: Path, lane: Execution = EXECUTION_RUNNER, pkg: str = "a") -> str | None:
    manifests = parse_all(tmp_path)
    validate_graph(manifests)
    by_pkg = {m.package_name: m for m in manifests}
    by_repo = {m.repo: m for m in manifests}
    closures = compute_transitive_consumers(manifests)
    return render_orchestrator_workflow(by_pkg[pkg], by_pkg, by_repo, closures, lane=lane)


def _orch(tmp_path: Path, lane: Execution = EXECUTION_RUNNER) -> str:
    out = _render_orch(tmp_path, lane)
    assert out is not None
    return out


def _consumer(tmp_path: Path, pkg: str, lane: Execution = EXECUTION_RUNNER) -> str:
    manifests = parse_all(tmp_path)
    validate_graph(manifests)
    by_pkg = {m.package_name: m for m in manifests}
    out = render_workflow(by_pkg[pkg], by_pkg, lane=lane)
    assert out is not None
    return out


@pytest.mark.parametrize(
    ("body", "match"),
    [
        pytest.param(
            """
            [matrix.build]
            triggers = ["upstream-change", "rebuild-request"]
            defaults.job-script = "./.ci/build.sh"
            bogus = "x"

            [[matrix.build.include]]
            runs-on = "ubuntu-latest"
            """,
            "unknown key",
            id="unknown-matrix-key",
        ),
        pytest.param(
            """
            [matrix.build]
            triggers = ["rebuild-request"]
            needs = []

            [[matrix.build.include]]
            runs-on = "ubuntu-latest"
            """,
            "a leg has no `job-script`",
            id="triggered-kind-without-job-script",
        ),
        pytest.param(
            """
            [matrix.build]
            artifact-prefix = ""
            triggers = ["rebuild-request"]
            defaults.job-script = "./.ci/build.sh"
            needs = []

            [[matrix.build.include]]
            runs-on = "ubuntu-latest"
            """,
            "artifact-prefix must be a non-empty string",
            id="empty-artifact-prefix",
        ),
        pytest.param(
            """
            [[trigger-downstream]]
            repo = "org/b"
            extra = "nope"
            """,
            "must define exactly 'repo' and 'ref'",
            id="trigger-downstream-unknown-key",
        ),
        pytest.param(
            """
            [[trigger-downstream]]
            repo = "org/b"
            """,
            "must define exactly 'repo' and 'ref'",
            id="trigger-downstream-without-ref",
        ),
        pytest.param(
            """
            [[trigger-downstream]]
            repo = "org/b"
            ref = "main"

            [[trigger-downstream]]
            repo = "org/b"
            ref = "main"
            """,
            "duplicate",
            id="duplicate-trigger-downstream",
        ),
        pytest.param(
            """
            [matrix.test]
            reuse-matrix = "build"
            triggers = ["upstream-change", "rebuild-request"]
            defaults.job-script = "./.ci/build.sh"
            needs = ["build"]
            """,
            "reuse-matrix",
            id="reuse-matrix-target-missing",
        ),
        pytest.param(
            """
            [package]
            name = "a"
            prefix = "a"
            repo = "org/a"
            visibility = "secret"
            compiler-inputs = []
            [matrix.build]
            triggers = ["rebuild-request"]
            defaults.job-script = "./.ci/build.sh"
            [[matrix.build.include]]
            runs-on = "ubuntu-latest"
            """,
            "visibility",
            id="invalid-visibility",
        ),
        pytest.param(
            """
            [package]
            name = "a"
            prefix = "a"
            repo = "org/a"
            compiler-inputs = []
            [matrix.build]
            triggers = ["rebuild-request"]
            defaults.job-script = "./.ci/build.sh"
            [[matrix.build.include]]
            runs-on = "ubuntu-latest"
            """,
            r"\[package\]\.visibility Field required",
            id="missing-visibility",
        ),
        pytest.param(
            """
            [package]
            visibility = "private"
            name = "a"
            prefix = "a"
            repo = "org/a"
            submodules = "yes"
            compiler-inputs = []
            [matrix.build]
            triggers = ["rebuild-request"]
            defaults.job-script = "./.ci/build.sh"
            [[matrix.build.include]]
            runs-on = "ubuntu-latest"
            """,
            "submodules",
            id="invalid-submodules",
        ),
        pytest.param(
            """
            [package]
            visibility = "private"
            name = "a"
            prefix = "a"
            repo = "org/a"
            git-read = ["other/bindman"]
            compiler-inputs = []
            [matrix.build]
            triggers = ["rebuild-request"]
            defaults.job-script = "./.ci/build.sh"
            [[matrix.build.include]]
            runs-on = "ubuntu-latest"
            """,
            "one app token covers one owner, 'org'",
            id="git-read-foreign-owner",
        ),
        pytest.param(
            """
            [generated]
            header = "name: not-a-comment"
            """,
            r"\[generated\].header.*must be YAML comments",
            id="header-not-comments",
        ),
    ],
)
def test_schema_rejects(tmp_path: Path, body: str, match: str) -> None:
    write_repo(tmp_path, "a", body)
    with pytest.raises(SchemaError, match=match):
        parse_all(tmp_path)


def test_artifact_prefix_is_an_accepted_kind_key(tmp_path: Path) -> None:
    """resolve_deps applies the value; the generator only accepts the key."""
    write_repo(
        tmp_path,
        "a",
        """
        [package]
        visibility = "private"
        name = "a"
        prefix = "a-primary"
        repo = "org/a"
        compiler-inputs = []

        [matrix.build]
        triggers = ["rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []

        [matrix.build-secondary]
        artifact-prefix = "a-secondary"
        triggers = ["rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []

        [[matrix.build.include]]
        runs-on = "ubuntu-latest"

        [[matrix.build-secondary.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    [m] = parse_all(tmp_path)
    assert set(m.matrices) == {"build", "build-secondary"}


def test_setup_python_never_emitted(tmp_path: Path) -> None:
    """The leg's recipe picks its Python, as in the repo's own CI."""
    yaml = render_single(
        tmp_path,
        """
        [matrix.test]
        triggers = ["upstream-change"]
        defaults.job-script = "./.ci/build.sh"
        publishes = false
        needs = []

        [[matrix.test.include]]
        runs-on = "ubuntu-latest"
        python-version = "3.10"
        """,
    )
    assert "actions/setup-python" not in yaml
    assert "Set up Python" not in yaml


def test_job_name_defers_to_the_resolved_slot(tmp_path: Path) -> None:
    """The title comes from `_resolved.job-name` (see test_job_names)."""
    yaml = render_single(
        tmp_path,
        """
        [package]
        visibility = "private"
        name = "a"
        prefix = "a"
        repo = "org/a"
        compiler-inputs = ["cxx-compiler"]

        [matrix.build]
        triggers = ["rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []

        [[matrix.build.include]]
        cxx-compiler = "clang++-18"
        platform = "ubuntu-24.04"
        runs-on = "ubuntu-latest"

        [[matrix.build.include]]
        cxx-compiler = "g++-13"
        platform = "ubuntu-24.04"
        runs-on = "ubuntu-latest"
        """,
    )
    assert yaml.count("name: a/build (${{ matrix._resolved['job-name'] }})") == 1


def test_workflow_runs_the_job_script(tmp_path: Path) -> None:
    yaml = render_single(
        tmp_path,
        """
        [matrix.build]
        triggers = ["rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []

        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        build-type = "Release"
        """,
    )
    assert "actions/run-job-script@main" in yaml
    assert "deps-json: ${{ toJSON(matrix._resolved.deps) }}" in yaml
    assert "artifact-name: ${{ matrix._resolved['own-artifact-name'] }}" in yaml
    assert "Fetch resolved deps" in yaml
    assert "actions/fetch-deps@main" in yaml
    assert "actions/publish-artifact@main" in yaml
    assert "cmake-prefix-path: ${{ steps.deps.outputs.cmake-prefix-path }}" in yaml


def test_parse_manifest_text_round_trip() -> None:
    body = textwrap.dedent(
        """
        [package]
        visibility = "private"
        name = "a"
        prefix = "a"
        repo = "org/a"
        compiler-inputs = []

        [[trigger-downstream]]
        repo = "org/b"
        ref = "main"

        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []

        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """
    )
    fake_path = Path("github://org/a@HEAD/.ci/manifest.toml")
    m = parse_manifest_text(body, fake_path)
    assert m.path == fake_path
    assert m.package_name == "a"
    assert m.repo == "org/a"
    assert [t.repo for t in m.triggers] == ["org/b"]
    assert "build" in m.matrices


def test_subset_invariant_violated(tmp_path: Path) -> None:
    write_repo(
        tmp_path,
        "a",
        """
        [[trigger-downstream]]
        repo = "org/b"
        ref = "main"

        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []

        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    write_repo(
        tmp_path,
        "b",
        """
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["a/build"]

        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    with pytest.raises(SchemaError, match="does not list .* as a \\[\\[deps\\]\\]"):
        validate_graph(parse_all(tmp_path))


def test_trigger_cycle(tmp_path: Path) -> None:
    for name, other in (("a", "b"), ("b", "a")):
        write_repo(
            tmp_path,
            name,
            f"""
            [package]
            visibility = "private"
            name = "{name}"
            prefix = "{name}"
            repo = "org/{name}"
            compiler-inputs = []

            [[deps]]
            repo = "org/{other}"
            package = "{other}"
            ref = "main"
            compiler-inputs = []

            [[trigger-downstream]]
            repo = "org/{other}"
            ref = "main"

            [matrix.build]
            triggers = ["upstream-change", "rebuild-request"]
            defaults.job-script = "./.ci/build.sh"
            needs = []
            [[matrix.build.include]]
            runs-on = "ubuntu-latest"
            """,
        )
    with pytest.raises(SchemaError, match="cycle"):
        validate_graph(parse_all(tmp_path))


@pytest.mark.parametrize(
    ("need", "match"),
    [("nope", "local kind 'nope'"), ("ghost/build", "unknown package 'ghost'")],
)
def test_dangling_need(tmp_path: Path, need: str, match: str) -> None:
    write_repo(
        tmp_path,
        "a",
        f"""
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["{need}"]

        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    with pytest.raises(SchemaError, match=match):
        validate_graph(parse_all(tmp_path))


def test_cross_repo_need_target_not_runnable(tmp_path: Path) -> None:
    """B needs a/internal, which has no 'upstream-change' trigger."""
    write_repo(
        tmp_path,
        "a",
        """
        [[trigger-downstream]]
        repo = "org/b"
        ref = "main"

        [matrix.internal]
        needs = []
        [[matrix.internal.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    write_repo(
        tmp_path,
        "b",
        """
        [[deps]]
        repo = "org/a"
        package = "a"
        ref = "main"
        compiler-inputs = []

        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["a/internal"]
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    with pytest.raises(SchemaError, match="has no triggers"):
        validate_graph(parse_all(tmp_path))


def test_reachability_violation(tmp_path: Path) -> None:
    """B needs a/build but A doesn't trigger B."""
    write_repo(
        tmp_path,
        "a",
        """
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    write_repo(
        tmp_path,
        "b",
        """
        [[deps]]
        repo = "org/a"
        package = "a"
        ref = "main"
        compiler-inputs = []

        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["a/build"]
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    with pytest.raises(SchemaError, match="orchestrator will never call us"):
        validate_graph(parse_all(tmp_path))


def _make_chain_abc(tmp_path: Path) -> None:
    """A -> B -> C (B pins C to develop), one runnable build kind each."""
    write_repo(
        tmp_path,
        "a",
        """
        [[trigger-downstream]]
        repo = "org/b"
        ref = "main"
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    write_repo(
        tmp_path,
        "b",
        """
        [[deps]]
        repo = "org/a"
        package = "a"
        ref = "main"
        compiler-inputs = []
        [[trigger-downstream]]
        repo = "org/c"
        ref = "develop"
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["a/build"]
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    write_repo(
        tmp_path,
        "c",
        """
        [[deps]]
        repo = "org/b"
        package = "b"
        ref = "main"
        compiler-inputs = []
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["b/build"]
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )


def test_transitive_cross_repo_needs_recurses(tmp_path: Path) -> None:
    _make_chain_abc(tmp_path)
    manifests = parse_all(tmp_path)
    validate_graph(manifests)
    by_pkg = {m.package_name: m for m in manifests}
    refs = transitive_cross_repo_needs(by_pkg["c"], "build", by_pkg)
    assert {(r.package, r.kind) for r in refs} == {("a", "build"), ("b", "build")}


def test_kind_filter_accepts_transitive_originator(tmp_path: Path) -> None:
    _make_chain_abc(tmp_path)
    yaml = _consumer(tmp_path, "c")
    assert "contains(fromJSON(inputs.from-jobs), 'a/build')" in yaml
    assert "contains(fromJSON(inputs.from-jobs), 'b/build')" in yaml
    assert "inputs.rebuild-request" in yaml


def test_chain_closure(tmp_path: Path) -> None:
    _make_chain_abc(tmp_path)
    manifests = parse_all(tmp_path)
    validate_graph(manifests)
    closures = compute_transitive_consumers(manifests)
    a_entry = closures["org/a"]["a/build"]
    assert a_entry["consumers"] == ["org/b", "org/c"]
    assert a_entry["expected-checks"] == ["b/build", "c/build"]
    b_entry = closures["org/b"]["b/build"]
    assert b_entry["consumers"] == ["org/c"]
    assert b_entry["expected-checks"] == ["c/build"]
    assert closures["org/c"] == {}


def test_diamond_closure(tmp_path: Path) -> None:
    """B -> C, B -> D, C -> E, D -> E: closure for `b/build` = {C, D, E}, no dupes."""
    write_repo(
        tmp_path,
        "b",
        """
        [[trigger-downstream]]
        repo = "org/c"
        ref = "main"
        [[trigger-downstream]]
        repo = "org/d"
        ref = "main"
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    for name in ("c", "d"):
        write_repo(
            tmp_path,
            name,
            f"""
            [package]
            visibility = "private"
            name = "{name}"
            prefix = "{name}"
            repo = "org/{name}"
            compiler-inputs = []
            [[deps]]
            repo = "org/b"
            package = "b"
            ref = "main"
            compiler-inputs = []
            [[trigger-downstream]]
            repo = "org/e"
            ref = "main"
            [matrix.build]
            triggers = ["upstream-change", "rebuild-request"]
            defaults.job-script = "./.ci/build.sh"
            needs = ["b/build"]
            [[matrix.build.include]]
            runs-on = "ubuntu-latest"
            """,
        )
    write_repo(
        tmp_path,
        "e",
        """
        [[deps]]
        repo = "org/c"
        package = "c"
        ref = "main"
        compiler-inputs = []
        [[deps]]
        repo = "org/d"
        package = "d"
        ref = "main"
        compiler-inputs = []
        [matrix.test]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["c/build", "d/build"]
        [[matrix.test.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    manifests = parse_all(tmp_path)
    validate_graph(manifests)
    b_entry = compute_transitive_consumers(manifests)["org/b"]["b/build"]
    assert b_entry["consumers"] == ["org/c", "org/d", "org/e"]
    assert b_entry["expected-checks"] == ["c/build", "d/build", "e/test"]


def test_external_trigger_pruned(tmp_path: Path) -> None:
    write_repo(
        tmp_path,
        "a",
        """
        [[trigger-downstream]]
        repo = "org/b"
        ref = "main"
        [[trigger-downstream]]
        repo = "external-org/external-repo"
        ref = "main"
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    write_repo(
        tmp_path,
        "b",
        """
        [[deps]]
        repo = "org/a"
        package = "a"
        ref = "main"
        compiler-inputs = []
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["a/build"]
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    manifests = parse_all(tmp_path)
    validate_graph(manifests)
    entry = compute_transitive_consumers(manifests)["org/a"]["a/build"]
    assert entry["consumers"] == ["org/b"]
    assert entry["expected-checks"] == ["b/build"]


def test_workflow_dispatch_trigger(tmp_path: Path) -> None:
    """workflow_call and workflow_dispatch share typed inputs; dispatch-id is dispatch-only."""
    _make_chain_abc(tmp_path)
    yaml = _consumer(tmp_path, "c")
    assert "  workflow_call:\n" in yaml
    assert "  workflow_dispatch:\n" in yaml
    for name in ("dispatch-id", "from-repo", "from-sha", "from-jobs", "rebuild-request", "branch", "fallback-ref"):
        assert f"{name}:\n" in yaml
    assert "default: ''" in yaml
    assert "run-name:" in yaml
    assert "${{ inputs.dispatch-id }}" in yaml
    assert "contains(fromJSON(inputs.from-jobs)," in yaml
    assert "inputs.rebuild-request" in yaml
    # A static package token: under workflow_call github.workflow is the caller's.
    assert "group: cross-repo-trigger-runner-c-${{ inputs.from-repo }}-${{ inputs.from-sha }}" in yaml
    assert "cancel-in-progress: false" in yaml


def test_workflow_mints_app_token_per_job(tmp_path: Path) -> None:
    """Masked outputs are redacted across needs, so each job mints its own token."""
    _make_chain_abc(tmp_path)
    yaml = _consumer(tmp_path, "c")
    assert yaml.count("actions/create-github-app-token@v3") + yaml.count("actions/mint-token@main") >= 2
    assert "${{ steps.mint.outputs.token }}" in yaml
    assert "needs.resolve.outputs.app-token" not in yaml


def test_build_leg_token_is_scoped_and_not_left_for_the_job_script(tmp_path: Path) -> None:
    _make_chain_abc(tmp_path)
    doc = yaml.safe_load(_consumer(tmp_path, "c"))
    for jid, job in doc["jobs"].items():
        steps = job.get("steps", [])
        for step in steps:
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False, jid
        if jid in ("resolve", "rebuild-producers") or jid.startswith("check-"):
            continue
        [mint] = [s for s in steps if s.get("id") == "mint"]
        assert mint["with"]["client-id"] == "${{ vars.CI_READER_APP_CLIENT_ID }}", jid
        assert mint["with"]["permissions"] == "contents:read actions:read", jid
        assert "CI_REPORTER_APP" not in str(steps), jid


def test_resolve_token_reads_pull_requests(tmp_path: Path) -> None:
    _make_chain_abc(tmp_path)
    doc = yaml.safe_load(_consumer(tmp_path, "c"))
    [mint] = [s for s in doc["jobs"]["resolve"]["steps"] if s.get("id") == "mint"]
    assert mint["with"]["permissions"] == "contents:read actions:read pull-requests:read"


def test_workflow_uses_pick_ref(tmp_path: Path) -> None:
    _make_chain_abc(tmp_path)
    yaml = _consumer(tmp_path, "c")
    assert "actions/pick-ref@main" in yaml
    assert "ref: ${{ steps.pick.outputs.ref }}" in yaml
    assert "ref: ${{ inputs.resolved-ref || needs.resolve.outputs.ref }}" in yaml
    # Under workflow_call github.repository is the caller's, so both checkouts pin it.
    assert yaml.count("repository: org/c") == 2


def test_orchestrator_basic(tmp_path: Path) -> None:
    """A's orchestrator calls B and C flat as reusable workflows, C after B."""
    _make_chain_abc(tmp_path)
    yaml = _orch(tmp_path)
    assert "name: Downstream runner (a)" in yaml
    assert "${{ needs.context.outputs.head-sha }}" in yaml
    assert "${{ needs.context.outputs.head-branch }}" in yaml
    assert (
        "if: ${{ (needs.context.outputs.ci-conclusion == 'success') && needs['label-gate'].outputs.run == 'true' }}"
        in yaml
    )
    assert "group: trigger-downstream-runner-${{ github.event.workflow_run.head_sha || inputs.pull-request }}" in yaml
    assert "cancel-in-progress: true" in yaml
    assert "dispatch-and-wait" not in yaml
    assert "uses: org/b/.github/workflows/cross-repo-trigger.yml@main" in yaml
    assert "uses: org/c/.github/workflows/cross-repo-trigger.yml@develop" in yaml
    assert "secrets: inherit" in yaml
    assert "from-repo: ${{ github.repository }}" in yaml
    assert "from-sha: ${{ needs.context.outputs.head-sha }}" in yaml
    assert "branch: ${{ needs.context.outputs.head-branch }}" in yaml
    assert "fallback-ref: main" in yaml
    assert "fallback-ref: develop" in yaml
    assert "from-jobs:" in yaml
    assert '["a/build"]' in yaml
    assert "  validate:\n" in yaml
    assert "actions/validate-generated-workflows@main" in yaml
    assert "needs: [ci-approval, context, label-gate, validate]\n" in yaml
    assert "needs: [ci-approval, context, label-gate, validate, resolve, rebuild-producers, b]\n" in yaml
    assert "create-github-app-token" not in yaml
    assert "  report-start:\n" in yaml
    assert "  report-result:\n" in yaml
    assert "downstream/runner" in yaml


def test_orchestrator_returns_none_for_leaf(tmp_path: Path) -> None:
    _make_chain_abc(tmp_path)
    assert _render_orch(tmp_path, pkg="c") is None


def _make_chain_ab(tmp_path: Path, *, a_vis: str = "public", b_vis: str = "public", hpc: bool = False) -> None:
    """A -> B with per-repo visibility; `hpc` adds a build-hpc kind needing the upstream's."""

    def hpc_kind(needs: str) -> str:
        if not hpc:
            return ""
        return f"""
        [matrix.build-hpc]
        execution = "hpc-atos"
        triggers = ["upstream-change", "rebuild-request"]
        needs = {needs}
        [[matrix.build-hpc.include]]
        runs-on = "hpc"
        site = "hpc-batch"
        job-script = "./.ci/hpc/build.sh"
        """

    write_repo(
        tmp_path,
        "a",
        f"""
        [package]
        name = "a"
        prefix = "a"
        repo = "org/a"
        visibility = "{a_vis}"
        compiler-inputs = []
        ci-schedule = "7 0 * * *"
        [[trigger-downstream]]
        repo = "org/b"
        ref = "main"
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        {hpc_kind("[]")}
        """,
    )
    write_repo(
        tmp_path,
        "b",
        f"""
        [package]
        name = "b"
        prefix = "b"
        repo = "org/b"
        visibility = "{b_vis}"
        compiler-inputs = []
        [[deps]]
        repo = "org/a"
        package = "a"
        ref = "main"
        compiler-inputs = []
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["a/build"]
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        {hpc_kind('["a/build-hpc"]')}
        """,
    )


def _build_checkouts(tmp_path: Path, lane: Execution) -> list[dict[str, Any]]:
    doc = yaml.safe_load(_consumer(tmp_path, "a", lane))
    return [
        step["with"]
        for job in doc["jobs"].values()
        for step in job.get("steps", [])
        if step.get("uses") == "actions/checkout@v6" and "needs.resolve" in str(step["with"].get("ref"))
    ]


@pytest.mark.parametrize("lane", [EXECUTION_RUNNER, EXECUTION_HPC_ATOS])
def test_submodules_reach_the_build_checkout(tmp_path: Path, lane: Execution) -> None:
    _make_chain_ab(tmp_path, hpc=True)
    assert not any("submodules" in c for c in _build_checkouts(tmp_path, lane))
    manifest = tmp_path / "a" / ".ci" / "manifest.toml"
    manifest.write_text(
        manifest.read_text().replace("compiler-inputs = []", 'compiler-inputs = []\nsubmodules = "recursive"', 1)
    )
    checkouts = _build_checkouts(tmp_path, lane)
    assert checkouts and all(c["submodules"] == "recursive" for c in checkouts)


def _build_steps(tmp_path: Path, lane: Execution) -> list[dict[str, Any]]:
    doc = yaml.safe_load(_consumer(tmp_path, "a", lane))
    return [step for job in doc["jobs"].values() for step in job.get("steps", []) if job.get("strategy")]


@pytest.mark.parametrize("lane", [EXECUTION_RUNNER, EXECUTION_HPC_ATOS])
def test_git_read_mints_a_read_only_token_for_the_runner_script(tmp_path: Path, lane: Execution) -> None:
    _make_chain_ab(tmp_path, hpc=True)
    assert not any(s.get("id") == "git-read" for s in _build_steps(tmp_path, lane))
    manifest = tmp_path / "a" / ".ci" / "manifest.toml"
    manifest.write_text(
        manifest.read_text().replace(
            "compiler-inputs = []", 'compiler-inputs = []\ngit-read = ["org/bindman", "org/tools"]', 1
        )
    )
    steps = _build_steps(tmp_path, lane)
    mints = [s for s in steps if s.get("id") == "git-read"]
    scripts = [s for s in steps if str(s.get("uses", "")).startswith("ecmwf/ci-infrastructure/actions/run-job-script")]
    if lane == EXECUTION_HPC_ATOS:
        assert not mints
        return
    assert mints and all(
        m["with"]["repositories"] == "bindman,tools" and m["with"]["permissions"] == "contents:read" for m in mints
    )
    assert scripts and all(s["with"]["git-token"] == "${{ steps.git-read.outputs.token }}" for s in scripts)


@pytest.mark.parametrize(("lane", "required"), [(EXECUTION_RUNNER, None), (EXECUTION_HPC_ATOS, "run-hpc-ci")])
def test_the_hpc_lane_also_needs_run_hpc_ci(tmp_path: Path, lane: Execution, required: str | None) -> None:
    """Without it, the commit's CI built no HPC artifacts for the consumers to build against."""
    _make_chain_ab(tmp_path, hpc=True)
    doc = yaml.safe_load(_orch(tmp_path, lane))
    gate = next(s for s in doc["jobs"]["label-gate"]["steps"] if s.get("id") == "gate")
    assert gate["with"].get("require-label") == required


def test_public_upstream_dispatches_private_consumer(tmp_path: Path) -> None:
    """`uses:` would render the private repo's jobs into the public run."""
    _make_chain_ab(tmp_path, a_vis="public", b_vis="private")
    yaml = _orch(tmp_path)
    assert "uses: org/b/.github/workflows/cross-repo-trigger.yml@main" not in yaml
    assert "actions/dispatch-and-wait@main" in yaml
    assert "consumer-repo: org/b" in yaml
    assert "artifact-names: ''" in yaml
    assert "wait-for-run-conclusion: 'true'" in yaml
    assert "from-jobs:" in yaml
    assert '["a/build"]' in yaml


@pytest.mark.parametrize(("a_vis", "b_vis"), [("private", "private"), ("private", "public")])
def test_private_upstream_uses_workflow_call(tmp_path: Path, a_vis: str, b_vis: str) -> None:
    _make_chain_ab(tmp_path, a_vis=a_vis, b_vis=b_vis)
    yaml = _orch(tmp_path)
    assert "uses: org/b/.github/workflows/cross-repo-trigger.yml@main" in yaml
    assert "dispatch-and-wait" not in yaml


def test_check_runs_are_reported_beside_the_legs(tmp_path: Path) -> None:
    """Only a workflow_dispatch with from-jobs reports check runs, from jobs that hold the reporter key and no code."""
    _make_chain_ab(tmp_path, a_vis="public", b_vis="private")
    jobs = yaml.safe_load(_consumer(tmp_path, "b"))["jobs"]
    start, finish = jobs["check-start__b__build"], jobs["check-finish__b__build"]

    assert "github.event_name == 'workflow_dispatch' && inputs.from-jobs != '[]'" in start["if"]
    assert start["needs"] == ["resolve"]
    assert finish["needs"] == ["check-start__b__build", "b__build"]
    assert finish["permissions"] == {"actions": "read"}
    for job, phase in ((start, "start"), (finish, "finish")):
        (step,) = job["steps"]
        assert step["uses"] == "ecmwf/ci-infrastructure/actions/report-check-runs@main"
        assert step["with"]["phase"] == phase
        assert step["with"]["client-id"] == "${{ vars.CI_REPORTER_APP_CLIENT_ID }}"
        assert step["with"]["head-repo"] == "${{ inputs.from-repo }}"
    assert start["steps"][0]["with"]["job-name"] == "b/build"
    assert finish["steps"][0]["with"]["job-result"] == "${{ needs.b__build.result }}"
    assert "check-start__b__build" not in jobs["b__build"]["needs"]


def test_kind_job_announces_its_image_before_the_checkout(tmp_path: Path) -> None:
    """Announced before checkout, so a checkout failure still names the image."""
    _make_chain_ab(tmp_path, a_vis="public", b_vis="private")
    by_pkg = {m.package_name: m for m in parse_all(tmp_path)}
    for lane in (EXECUTION_RUNNER, EXECUTION_HPC_ATOS):
        rendered = render_workflow(by_pkg["b"], by_pkg, lane=lane)
        if rendered is None:
            continue
        for job_name, job in yaml.safe_load(rendered)["jobs"].items():
            uses = [s.get("uses", "") for s in job.get("steps") or []]
            if "ecmwf/ci-infrastructure/actions/announce-image@main" not in uses:
                continue
            announce = uses.index("ecmwf/ci-infrastructure/actions/announce-image@main")
            checkouts = [i for i, u in enumerate(uses) if u.startswith("actions/checkout@")]
            assert checkouts, f"{lane}/{job_name}: expected a checkout step"
            assert announce < checkouts[0], f"{lane}/{job_name}: image announced after the checkout"


def test_announce_image_action_needs_nothing_from_this_repo() -> None:
    """Pure bash: no bootstrap, no checkout, no nested action."""
    action = Path(__file__).resolve().parents[1] / "actions" / "announce-image" / "action.yml"
    steps = yaml.safe_load(action.read_text())["runs"]["steps"]
    assert [s for s in steps if "run" in s], "expected an inline script"
    assert not [s for s in steps if "uses" in s], "announce-image must not compose another action"
    script = "\n".join(s.get("run", "") for s in steps)
    for forbidden in (
        "_ensure-python-ci-infrastructure",
        "setup-ci-infrastructure",
        "CI_INFRASTRUCTURE_PYTHON",
        "pip ",
    ):
        assert forbidden not in script, f"{forbidden} reintroduces a bootstrap dependency"


def test_dispatch_and_wait_never_ingests_remote_logs() -> None:
    action = Path(__file__).resolve().parents[1] / "actions" / "dispatch-and-wait" / "action.yml"
    text = action.read_text()
    assert "run view" not in text
    assert "--log" not in text


def test_resolve_consumer_refs_picks_chain_refs(tmp_path: Path) -> None:
    _make_chain_abc(tmp_path)
    by_repo = {m.repo: m for m in parse_all(tmp_path)}
    assert resolve_consumer_refs(by_repo["org/a"], by_repo) == {"org/b": "main", "org/c": "develop"}


def test_resolve_consumer_refs_disagreement_errors(tmp_path: Path) -> None:
    """Two paths reach D with different refs."""
    write_repo(
        tmp_path,
        "a",
        """
        [[trigger-downstream]]
        repo = "org/b"
        ref = "main"
        [[trigger-downstream]]
        repo = "org/c"
        ref = "main"
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    for name, ref in (("b", "main"), ("c", "develop")):
        write_repo(
            tmp_path,
            name,
            f"""
            [package]
            visibility = "private"
            name = "{name}"
            prefix = "{name}"
            repo = "org/{name}"
            compiler-inputs = []
            [[deps]]
            repo = "org/a"
            package = "a"
            ref = "main"
            compiler-inputs = []
            [[trigger-downstream]]
            repo = "org/d"
            ref = "{ref}"
            [matrix.build]
            triggers = ["upstream-change", "rebuild-request"]
            defaults.job-script = "./.ci/build.sh"
            needs = ["a/build"]
            [[matrix.build.include]]
            runs-on = "ubuntu-latest"
            """,
        )
    write_repo(
        tmp_path,
        "d",
        """
        [[deps]]
        repo = "org/b"
        package = "b"
        ref = "main"
        compiler-inputs = []
        [[deps]]
        repo = "org/c"
        package = "c"
        ref = "main"
        compiler-inputs = []
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["b/build", "c/build"]
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    manifests = parse_all(tmp_path)
    validate_graph(manifests)
    by_repo = {m.repo: m for m in manifests}
    with pytest.raises(SchemaError, match="ref disagreement"):
        resolve_consumer_refs(by_repo["org/a"], by_repo)


def test_orchestrator_emits_one_job_per_consumer_with_all_originator_kinds(tmp_path: Path) -> None:
    write_repo(
        tmp_path,
        "a",
        """
        [[trigger-downstream]]
        repo = "org/b"
        ref = "main"
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        [matrix.test]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["build"]
        [[matrix.test.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    write_repo(
        tmp_path,
        "b",
        """
        [[deps]]
        repo = "org/a"
        package = "a"
        ref = "main"
        compiler-inputs = []
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["a/build", "a/test"]
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    doc = yaml.safe_load(_orch(tmp_path))
    assert sorted(doc["jobs"]) == [
        "b",
        "ci-approval",
        "context",
        "label-gate",
        "rebuild-producers",
        "report-ci-failure",
        "report-result",
        "report-start",
        "resolve",
        "validate",
    ]
    assert json.loads(doc["jobs"]["b"]["with"]["from-jobs"]) == ["a/build", "a/test"]
    assert doc["jobs"]["b"]["name"] == "b"


@pytest.mark.parametrize(("visibility", "runner"), [("public", PUBLIC_RUNNER), ("private", SLIM_RUNNER)])
def test_public_repos_run_api_jobs_on_ubuntu_latest(tmp_path: Path, visibility: str, runner: str) -> None:
    write_repo(
        tmp_path,
        "a",
        f"""
        [package]
        visibility = "{visibility}"
        name = "a"
        prefix = "a"
        repo = "org/a"
        compiler-inputs = []
        """,
    )
    [m] = parse_all(tmp_path)
    jobs = yaml.safe_load(render_sync_branch_workflow(m))["jobs"]
    assert {job["runs-on"] for job in jobs.values()} == {runner}


def test_job_runners(tmp_path: Path) -> None:
    """API-only jobs use SLIM_RUNNER, package jobs PACKAGE_RUNNER, kind jobs the leg's runs-on."""
    write_repo(
        tmp_path,
        "a",
        """
        [[trigger-downstream]]
        repo = "org/b"
        ref = "main"
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []
        [[matrix.build.include]]
        runs-on = "arc-sandbox-cci2"
        """,
    )
    write_repo(
        tmp_path,
        "b",
        """
        [[deps]]
        repo = "org/a"
        package = "a"
        ref = "main"
        compiler-inputs = []
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["a/build"]
        [[matrix.build.include]]
        runs-on = "arc-sandbox-cci2"
        """,
    )
    consumer = yaml.safe_load(_consumer(tmp_path, "b"))
    assert consumer["jobs"]["b__build"]["runs-on"] == "${{ matrix['runs-on'] }}"
    orch = yaml.safe_load(_orch(tmp_path))["jobs"]
    assert orch["context"]["runs-on"] == SLIM_RUNNER
    validate = orch["validate"]
    for job in (consumer["jobs"]["resolve"], validate):
        assert job["runs-on"] == PACKAGE_RUNNER
        assert "container" not in job


def test_orchestrator_orders_per_consumer(tmp_path: Path) -> None:
    """One caller job per consumer carrying every originator kind; c's job needs b's."""
    kinds = """
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = {build}
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        [matrix.build-hpc]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = {build_hpc}
        [[matrix.build-hpc.include]]
        runs-on = "ubuntu-latest"
        """
    write_repo(
        tmp_path,
        "a",
        '\n        [[trigger-downstream]]\n        repo = "org/b"\n        ref = "main"'
        + kinds.format(build="[]", build_hpc="[]"),
    )
    write_repo(
        tmp_path,
        "b",
        '\n        [[deps]]\n        repo = "org/a"\n        package = "a"'
        + '\n        ref = "main"\n        compiler-inputs = []'
        + kinds.format(build='["a/build"]', build_hpc='["a/build-hpc"]')
        + '        [[trigger-downstream]]\n        repo = "org/c"\n        ref = "main"\n',
    )
    write_repo(
        tmp_path,
        "c",
        '\n        [[deps]]\n        repo = "org/b"\n        package = "b"'
        + '\n        ref = "main"\n        compiler-inputs = []'
        + kinds.format(build='["b/build"]', build_hpc='["b/build-hpc"]'),
    )

    # build-hpc here is only a name; neither kind sets execution = "hpc-atos".
    doc = yaml.safe_load(_orch(tmp_path))
    assert sorted(doc["jobs"]) == [
        "b",
        "c",
        "ci-approval",
        "context",
        "label-gate",
        "rebuild-producers",
        "report-ci-failure",
        "report-result",
        "report-start",
        "resolve",
        "validate",
    ]
    assert doc["jobs"]["b"]["needs"] == [
        "ci-approval",
        "context",
        "label-gate",
        "validate",
        "resolve",
        "rebuild-producers",
    ]
    assert doc["jobs"]["c"]["needs"] == [
        "ci-approval",
        "context",
        "label-gate",
        "validate",
        "resolve",
        "rebuild-producers",
        "b",
    ]
    assert json.loads(doc["jobs"]["b"]["with"]["from-jobs"]) == ["a/build", "a/build-hpc"]
    assert json.loads(doc["jobs"]["c"]["with"]["from-jobs"]) == ["a/build", "a/build-hpc"]
    assert _render_orch(tmp_path, EXECUTION_HPC_ATOS) is None


def _leaf_manifest(name: str, repo: str, *, hpc: bool = False) -> str:
    """A leaf producer with one runnable kind on one lane."""
    if hpc:
        return (
            f'[package]\nname = "{name}"\nprefix = "{name}"\nrepo = "{repo}"\ncompiler-inputs = []\n'
            'visibility = "private"\n'
            '[matrix.build-hpc]\nexecution = "hpc-atos"\ntriggers = ["rebuild-request"]\n'
            "needs = []\n"
            '[[matrix.build-hpc.include]]\nruns-on = "hpc"\nsite = "hpc-batch"\n'
            'job-script = "./.ci/hpc/build.sh"\n'
        )
    return (
        f'[package]\nname = "{name}"\nprefix = "{name}"\nrepo = "{repo}"\ncompiler-inputs = []\n'
        'visibility = "private"\n'
        '[matrix.build]\ntriggers = ["rebuild-request"]\ndefaults.job-script = "./.ci/build.sh"\n'
        'needs = []\n[[matrix.build.include]]\nruns-on = "ubuntu-latest"\n'
    )


def test_render_workflow_none_for_absent_lane(tmp_path: Path) -> None:
    _make_chain_abc(tmp_path)
    by_pkg = {m.package_name: m for m in parse_all(tmp_path)}
    assert render_workflow(by_pkg["c"], by_pkg, lane=EXECUTION_RUNNER) is not None
    assert render_workflow(by_pkg["c"], by_pkg, lane=EXECUTION_HPC_ATOS) is None


def test_lane_split_consumer_files(tmp_path: Path) -> None:
    _make_chain_ab(tmp_path, hpc=True)
    runner = _consumer(tmp_path, "b", EXECUTION_RUNNER)
    hpc = _consumer(tmp_path, "b", EXECUTION_HPC_ATOS)

    assert "['build-hpc']" not in runner
    assert "b__build:\n" in runner
    assert "['build-hpc']" in hpc
    assert "b__build_hpc:\n" in hpc
    assert "b__build:\n" not in hpc

    assert "group: cross-repo-trigger-runner-b-${{ inputs.from-repo }}-${{ inputs.from-sha }}" in runner
    assert "group: cross-repo-trigger-hpc-atos-b-${{ inputs.from-repo }}-${{ inputs.from-sha }}" in hpc


def test_resolve_outputs_read_custom_kinds_from_json(tmp_path: Path) -> None:
    _make_chain_ab(tmp_path)
    manifest = tmp_path / "b" / ".ci" / "manifest.toml"
    manifest.write_text(
        manifest.read_text()
        + textwrap.dedent(
            """
            [matrix.fortran]
            triggers = ["upstream-change", "rebuild-request"]
            defaults.job-script = "./.ci/build.sh"
            needs = ["a/build"]
            [[matrix.fortran.include]]
            runs-on = "ubuntu-latest"
            """
        )
    )
    doc = yaml.safe_load(_consumer(tmp_path, "b"))

    assert doc["jobs"]["resolve"]["outputs"]["json"] == "${{ steps.r.outputs.json }}"
    assert doc["jobs"]["b__fortran"]["strategy"]["matrix"] == (
        "${{ fromJSON(inputs.resolved || needs.resolve.outputs.json)['fortran'] }}"
    )


_DISPATCH_INPUTS: Final = {
    "pull-request": {
        "description": "Number of the pull request whose commit to run downstream CI for",
        "required": True,
        "type": "string",
    },
    "level": {
        "description": "'all', or the highest consumer level to run (as the run-downstream-ci labels)",
        "required": True,
        "default": "1",
        "type": "string",
    },
}


def test_orchestrator_workflow_run_trigger_and_gate(tmp_path: Path) -> None:
    _make_chain_ab(tmp_path, hpc=True)
    for lane, suffix, label in ((EXECUTION_RUNNER, "", "runner"), (EXECUTION_HPC_ATOS, "-hpc-atos", "HPC")):
        orch = _orch(tmp_path, lane)
        doc = yaml.safe_load(orch)
        assert doc["name"] == f"Downstream {label} (a)"
        # PyYAML reads the bare key `on` as True. No pull_request: its runs would list on the pull request.
        assert doc[True] == {
            "workflow_run": {"workflows": ["CI"], "types": ["completed"]},
            "workflow_dispatch": {"inputs": _DISPATCH_INPUTS},
        }
        gate = "${{ (needs.context.outputs.ci-conclusion == 'success') && needs['label-gate'].outputs.run == 'true' }}"
        assert doc["jobs"]["validate"]["if"] == gate
        assert doc["jobs"]["report-start"]["if"] == gate
        assert doc["jobs"]["b"]["uses"].endswith(f"cross-repo-trigger{suffix}.yml@main")


def test_orchestrator_posts_commit_status(tmp_path: Path) -> None:
    _make_chain_ab(tmp_path, hpc=True)
    doc = yaml.safe_load(_orch(tmp_path))

    start = doc["jobs"]["report-start"]["steps"][-1]["run"]
    assert "gh api -X POST" in start
    assert "/repos/${{ github.repository }}/statuses/${{ needs.context.outputs.head-sha }}" in start
    assert "state=pending" in start
    assert "downstream/runner" in start

    result = doc["jobs"]["report-result"]
    assert result["needs"] == ["ci-approval", "context", "label-gate", "validate", "b"]
    assert (
        result["if"] == "${{ (always() && needs.context.outputs.ci-conclusion == 'success') && "
        "needs['label-gate'].outputs.run == 'true' }}"
    )
    run = result["steps"][-1]["run"]
    assert "${{ needs.validate.result }}" in run
    assert "${{ needs.b.result }}" in run
    assert "state=failure" in run
    assert "downstream/runner" in run

    orch_hpc = _orch(tmp_path, EXECUTION_HPC_ATOS)
    assert "downstream/hpc-atos" in orch_hpc
    assert "downstream/runner" not in orch_hpc


def test_orchestrator_posts_ci_failure_status(tmp_path: Path) -> None:
    """report-ci-failure fires on exactly the runs the success-gated jobs skip."""
    _make_chain_ab(tmp_path, hpc=True)
    for lane, context in ((EXECUTION_RUNNER, "downstream/runner"), (EXECUTION_HPC_ATOS, "downstream/hpc-atos")):
        job = yaml.safe_load(_orch(tmp_path, lane))["jobs"]["report-ci-failure"]
        assert (
            job["if"]
            == "${{ (needs.context.outputs.ci-conclusion != 'success' && needs.context.outputs.ci-conclusion != '') "
            "&& needs['label-gate'].outputs.run == 'true' }}"
        )
        run = job["steps"][-1]["run"]
        assert "gh api -X POST" in run
        assert "-f state=failure" in run
        assert f"-f context='{context}'" in run
        assert 'target_url="${{ needs.context.outputs.ci-url }}"' in run


def test_cross_package_deps_lane_scoped(tmp_path: Path) -> None:
    write_repo(tmp_path, "b", _leaf_manifest("b", "org/b"))
    write_repo(tmp_path, "d", _leaf_manifest("d", "org/d", hpc=True))
    write_repo(
        tmp_path,
        "c",
        """
        [matrix.build]
        triggers = ["upstream-change"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["b/build"]
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        [matrix.build-hpc]
        execution = "hpc-atos"
        triggers = ["upstream-change"]
        needs = ["d/build-hpc"]
        [[matrix.build-hpc.include]]
        runs-on = "hpc"
        site = "hpc-batch"
        job-script = "./.ci/hpc/build.sh"
        """,
    )
    by_pkg = {m.package_name: m for m in parse_all(tmp_path)}
    scope = ["b", "c", "d"]
    assert _cross_package_deps(scope, by_pkg, lane=EXECUTION_RUNNER) == {"b": set(), "c": {"b"}, "d": set()}
    assert _cross_package_deps(scope, by_pkg, lane=EXECUTION_HPC_ATOS) == {"b": set(), "c": {"d"}, "d": set()}


def test_hpc_orchestrator_targets_hpc_files(tmp_path: Path) -> None:
    _make_chain_ab(tmp_path, a_vis="public", b_vis="private", hpc=True)
    runner_with = yaml.safe_load(_orch(tmp_path))["jobs"]["b"]["steps"][-1]["with"]
    assert "workflow-file" not in runner_with
    hpc_with = yaml.safe_load(_orch(tmp_path, EXECUTION_HPC_ATOS))["jobs"]["b"]["steps"][-1]["with"]
    assert hpc_with["workflow-file"] == "cross-repo-trigger-hpc-atos.yml"


def test_hpc_orchestrator_skips_consumers_without_hpc_kinds(tmp_path: Path) -> None:
    _make_chain_ab(tmp_path, hpc=True)
    b = (tmp_path / "b" / ".ci" / "manifest.toml").read_text()
    (tmp_path / "b" / ".ci" / "manifest.toml").write_text(
        b.replace("[[deps]]", '[[trigger-downstream]]\nrepo = "org/c"\nref = "main"\n[[deps]]', 1)
    )
    write_repo(
        tmp_path,
        "c",
        """
        [[deps]]
        repo = "org/b"
        package = "b"
        ref = "main"
        compiler-inputs = []
        [matrix.build]
        triggers = ["upstream-change"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["b/build"]
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    assert set(yaml.safe_load(_orch(tmp_path))["jobs"]) >= {"b", "c"}
    hpc_jobs = yaml.safe_load(_orch(tmp_path, EXECUTION_HPC_ATOS))["jobs"]
    assert "b" in hpc_jobs
    assert "c" not in hpc_jobs


def _make_fanout(tmp_path: Path, n: int, legs: int) -> None:
    """a triggers c0..c<n-1>, each with `legs` distinct-platform legs."""
    triggers = "\n".join(
        f'        [[trigger-downstream]]\n        repo = "org/c{i}"\n        ref = "main"' for i in range(n)
    )
    write_repo(
        tmp_path,
        "a",
        f"""
        [package]
        visibility = "private"
        name = "a"
        prefix = "a"
        repo = "org/a"
        compiler-inputs = []
{triggers}
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    includes = "\n".join(
        f'            [[matrix.build.include]]\n            platform = "p{i}"\n            runs-on = "ubuntu-latest"'
        for i in range(legs)
    )
    for i in range(n):
        write_repo(
            tmp_path,
            f"c{i}",
            f"""
            [package]
            visibility = "private"
            name = "c{i}"
            prefix = "c{i}"
            repo = "org/c{i}"
            compiler-inputs = []
            [[deps]]
            repo = "org/a"
            package = "a"
            ref = "main"
            compiler-inputs = []
            [matrix.build]
            triggers = ["upstream-change", "rebuild-request"]
            defaults.job-script = "./.ci/build.sh"
            needs = ["a/build"]
{includes}
            """,
        )


def test_orchestrator_caps_total_jobs(tmp_path: Path) -> None:
    _make_fanout(tmp_path, 5, 50)
    assert 5 * 50 > ORCHESTRATOR_MAX_TOTAL_JOBS
    with pytest.raises(SchemaError, match="exceeding the safety limit"):
        _render_orch(tmp_path)


def test_orchestrator_caps_reusable_workflows(tmp_path: Path) -> None:
    n = ORCHESTRATOR_MAX_REUSABLE_WORKFLOWS + 1
    _make_fanout(tmp_path, n, 1)
    # caller + resolve + leg per consumer, plus 4 bookkeeping jobs: under the job cap.
    assert n * 3 + 4 < ORCHESTRATOR_MAX_TOTAL_JOBS
    with pytest.raises(SchemaError, match="reusable workflows"):
        _render_orch(tmp_path)


def _without_leading_comments(text: str) -> str:
    lines = text.splitlines(keepends=True)
    body = [i for i, line in enumerate(lines) if line.strip() and not line.lstrip().startswith("#")]
    return "".join(lines[body[0] :])


_HEADER_MANIFEST: Final = """
    [generated]
    header = '''
    # SPDX-FileCopyrightText: 2026 ECMWF
    # SPDX-License-Identifier: Apache-2.0
    '''

    [matrix.build]
    triggers = ["upstream-change"]
    defaults.job-script = "./.ci/build.sh"
    [[matrix.build.include]]
    runs-on = "ubuntu-latest"
    platform = "linux"
    """


def test_generated_header_precedes_the_do_not_edit_banner(tmp_path: Path) -> None:
    rendered = render_single(tmp_path, _HEADER_MANIFEST)
    assert rendered.startswith(
        "# SPDX-FileCopyrightText: 2026 ECMWF\n# SPDX-License-Identifier: Apache-2.0\n\n# GENERATED FILE"
    )
    assert yaml.safe_load(rendered) == yaml.safe_load(_without_leading_comments(rendered))


def test_generated_header_round_trips_through_check(tmp_path: Path) -> None:
    rendered = render_single(tmp_path, _HEADER_MANIFEST)
    out = tmp_path / "wf.yml"
    out.write_text(rendered)
    assert _write_or_check_path(out, rendered, check=True) == (False, [])
    out.write_text(_without_leading_comments(rendered))
    assert _write_or_check_path(out, rendered, check=True) == (False, [])


def test_resolve_pins_the_upstream_change_or_the_rebuild_requests_pin(tmp_path: Path) -> None:
    _make_chain_abc(tmp_path)
    steps = yaml.safe_load(_consumer(tmp_path, "b"))["jobs"]["resolve"]["steps"]
    resolve = next(s for s in steps if s.get("id") == "r")
    assert resolve["with"]["pin"] == (
        "${{ !inputs.rebuild-request && (inputs.pin || format('{0}@{1}', inputs.from-repo, inputs.from-sha))"
        " || inputs.pin }}"
    )


def test_only_validate_opts_into_fork_code(tmp_path: Path) -> None:
    """validate checks out a fork's approved head commit, which it only parses; nothing else may."""
    _make_chain_abc(tmp_path)
    opted = set()
    for name, doc in (("orch", _orch(tmp_path)), ("b", _consumer(tmp_path, "b"))):
        jobs = yaml.safe_load(doc)["jobs"]
        for job_id, job in jobs.items():
            for step in job.get("steps", []):
                if "allow-unsafe-pr-checkout" in (step.get("with") or {}):
                    opted.add((name, job_id))
                    assert step["with"]["persist-credentials"] is False
    assert opted == {("orch", "validate")}
    assert "ci-approval" in yaml.safe_load(_orch(tmp_path))["jobs"]["validate"]["needs"]


def _drift_repo(tmp_path: Path) -> Path:
    write_repo(tmp_path, "a", _HEADER_MANIFEST)
    wf = tmp_path / "a" / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "cross-repo-trigger.yml").write_text("name: stale\non:\n  workflow_call: {}\njobs: {}\n")
    return tmp_path / "a"


def test_check_warns_on_drift_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    monkeypatch.chdir(_drift_repo(tmp_path))
    _run(".ci/manifest.toml", check=True, sibling_root=tmp_path)
    err = capsys.readouterr().err
    assert "::warning::generated files are out of date:" in err
    assert err.count("::warning::") == 1
    assert "cross-repo-trigger.yml" in err
    assert "This is a warning." in err


def test_check_fails_on_drift_when_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(_drift_repo(tmp_path))
    with pytest.raises(CIError, match="generated files are out of date"):
        _run(".ci/manifest.toml", check=True, sibling_root=tmp_path, fail_on_drift=True)


def test_fail_on_drift_without_check_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(_drift_repo(tmp_path))
    with pytest.raises(CIError, match="only applies with --check"):
        _run(".ci/manifest.toml", check=False, sibling_root=tmp_path, fail_on_drift=True)


def test_schema_violations_still_fail_in_warn_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_repo(
        tmp_path,
        "a",
        """
        [matrix.build]
        triggers = ["upstream-change"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["nonexistent-kind"]
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    monkeypatch.chdir(tmp_path / "a")
    with pytest.raises(CIError, match="nonexistent-kind"):
        _run(".ci/manifest.toml", check=True, sibling_root=tmp_path)


def test_write_or_check_path_modes(tmp_path: Path) -> None:
    out = tmp_path / ".github/workflows/cross-repo-trigger.yml"
    assert _write_or_check_path(out, "hello\n", check=False)[0] is True
    assert out.read_text() == "hello\n"
    assert _write_or_check_path(out, "hello\n", check=False)[0] is False
    assert _write_or_check_path(out, "different\n", check=True)[0] is True
    assert out.read_text() == "hello\n"
    assert _write_or_check_path(out, None, check=False)[0] is True
    assert not out.exists()
    assert _write_or_check_path(out, None, check=False)[0] is False


_RENDERED = "# GENERATED FILE - DO NOT EDIT.\nname: CI\non:\n  push: {}\njobs:\n  a:\n    runs-on: x\n"


@pytest.mark.parametrize(
    "checked_in",
    [
        pytest.param(_RENDERED.replace("name: CI\n", "# a comment\n\nname: CI\n"), id="comments-and-blank-lines"),
        pytest.param("jobs:\n  a:\n    runs-on: x\non:\n  push: {}\nname: CI\n", id="mapping-order"),
    ],
)
def test_check_ignores_formatting(tmp_path: Path, checked_in: str) -> None:
    out = tmp_path / "wf.yml"
    out.write_text(checked_in)
    assert _write_or_check_path(out, _RENDERED, check=True) == (False, [])


def test_check_reports_where_the_documents_differ(tmp_path: Path) -> None:
    out = tmp_path / "wf.yml"
    out.write_text(_RENDERED.replace("runs-on: x", "runs-on: y"))
    changed, where = _write_or_check_path(out, _RENDERED, check=True)
    assert changed is True
    assert where == [".jobs.a.runs-on: 'x' rendered, 'y' checked in"]


def test_check_names_the_on_key_not_the_yaml_1_1_boolean(tmp_path: Path) -> None:
    out = tmp_path / "wf.yml"
    out.write_text(_RENDERED.replace("push: {}", "pull_request: {}"))
    _, where = _write_or_check_path(out, _RENDERED, check=True)
    assert where and all(w.startswith(".on.") for w in where), where


def test_check_reports_an_unparseable_checked_in_file(tmp_path: Path) -> None:
    out = tmp_path / "wf.yml"
    out.write_text("jobs: [unclosed\n")
    changed, where = _write_or_check_path(out, _RENDERED, check=True)
    assert changed is True
    assert where and where[0].startswith("cannot parse the checked-in file:")


def test_write_restores_the_canonical_form(tmp_path: Path) -> None:
    """Unlike --check, a write removes a stray comment."""
    out = tmp_path / "wf.yml"
    out.write_text(_RENDERED.replace("name: CI\n", "# stray\nname: CI\n"))
    assert _write_or_check_path(out, _RENDERED, check=False) == (True, [])
    assert out.read_text() == _RENDERED


def test_local_sibling_layer_reads_clones_and_skips_missing(tmp_path: Path) -> None:
    (tmp_path / "upstream" / ".ci").mkdir(parents=True)
    (tmp_path / "upstream" / ".ci" / "manifest.toml").write_text('[package]\nname = "up"\n')

    got = _local_sibling_layer(
        [("ecmwf/upstream", "develop"), ("ecmwf/absent", "develop")],
        tmp_path,
        ".ci/manifest.toml",
    )

    assert got[("ecmwf/upstream", "develop")] == ('[package]\nname = "up"\n', False)
    assert got[("ecmwf/absent", "develop")] == (None, False)
    for ref in ("some-feature-branch", "HEAD"):
        got = _local_sibling_layer([("ecmwf/upstream", ref)], tmp_path, ".ci/manifest.toml")
        assert got[("ecmwf/upstream", ref)] == ('[package]\nname = "up"\n', False)


def _trigger_manifest(name: str, repo: str, targets: list[str]) -> str:
    blocks = "".join(f'\n[[trigger-downstream]]\nrepo = "{t}"\nref = "main"\n' for t in targets)
    return (
        f'[package]\nname = "{name}"\nprefix = "{name}"\nrepo = "{repo}"\nvisibility = "private"\n'
        "compiler-inputs = []\n\n"
        '[[matrix.build.include]]\nbuild-type = "Release"\nplatform = "ubuntu-24.04"\n\n'
        '[matrix.build]\ntriggers = ["rebuild-request"]\n'
        'defaults.job-script = "./.ci/build.sh"\nneeds = []\n' + blocks
    )


def test_warns_when_a_trigger_target_manifest_is_unreadable_on_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    local = parse_manifest_text(_trigger_manifest("up", "ecmwf/up", ["ecmwf/absent"]), tmp_path / ".ci/manifest.toml")
    monkeypatch.setattr(
        generate_downstream_ci, "fetch_manifests_layer", lambda layer, **_: {rr: (None, False) for rr in layer}
    )

    _fetch_sibling_manifests(local, None, ".ci/manifest.toml")

    err = capsys.readouterr().err
    assert "::warning::" in err
    assert "ecmwf/absent" in err
    assert "--sibling-root" in err


def test_a_missing_dep_clone_under_sibling_root_is_an_error(tmp_path: Path) -> None:
    text = _trigger_manifest("up", "ecmwf/up", [])
    text += '\n[[deps]]\nrepo = "ecmwf/absent"\npackage = "absent"\nref = "main"\ncompiler-inputs = []\n'
    local = parse_manifest_text(text, tmp_path / ".ci/manifest.toml")

    with pytest.raises(CIError, match="ecmwf/absent"):
        _fetch_sibling_manifests(local, None, ".ci/manifest.toml", sibling_root=tmp_path)


@pytest.mark.parametrize("direct", [True, False])
def test_a_trigger_target_not_rolled_out_is_skipped_with_a_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], direct: bool
) -> None:
    """The regenerator clones only the rolled-out repos; a target outside them has no jobs yet."""
    if direct:
        local = parse_manifest_text(
            _trigger_manifest("up", "ecmwf/up", ["ecmwf/absent"]), tmp_path / ".ci/manifest.toml"
        )
    else:
        (tmp_path / "mid" / ".ci").mkdir(parents=True)
        (tmp_path / "mid" / ".ci" / "manifest.toml").write_text(_trigger_manifest("mid", "ecmwf/mid", ["ecmwf/absent"]))
        local = parse_manifest_text(_trigger_manifest("up", "ecmwf/up", ["ecmwf/mid"]), tmp_path / ".ci/manifest.toml")

    got = _fetch_sibling_manifests(local, None, ".ci/manifest.toml", sibling_root=tmp_path)

    assert "ecmwf/absent" not in {m.repo for m in got}
    err = capsys.readouterr().err
    assert "::warning::" in err
    assert "ecmwf/absent" in err
    assert "not rolled out yet" in err


def test_only_siblings_may_use_unknown_keys(tmp_path: Path) -> None:
    newer = _trigger_manifest("down", "ecmwf/down", []).replace("[package]\n", "[package]\nabi = '1'\n", 1)
    path = tmp_path / "down" / ".ci" / "manifest.toml"
    path.parent.mkdir(parents=True)
    path.write_text(newer)
    local = parse_manifest_text(_trigger_manifest("up", "ecmwf/up", ["ecmwf/down"]), tmp_path / ".ci/manifest.toml")

    got = _fetch_sibling_manifests(local, None, ".ci/manifest.toml", sibling_root=tmp_path)

    assert [m.repo for m in got] == ["ecmwf/up", "ecmwf/down"]
    with pytest.raises(SchemaError, match="abi"):
        parse_manifest(path)


def test_no_warning_when_every_trigger_target_resolves(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "down" / ".ci").mkdir(parents=True)
    (tmp_path / "down" / ".ci" / "manifest.toml").write_text(_trigger_manifest("down", "ecmwf/down", []))
    local = parse_manifest_text(_trigger_manifest("up", "ecmwf/up", ["ecmwf/down"]), tmp_path / ".ci/manifest.toml")

    _fetch_sibling_manifests(local, None, ".ci/manifest.toml", sibling_root=tmp_path)

    assert "::warning::" not in capsys.readouterr().err


def test_no_script_takes_the_leg_inline(tmp_path: Path) -> None:
    """A quote in the leg must never become shell syntax."""
    rendered = render_single(
        tmp_path,
        """
        [matrix.build]
        triggers = ["upstream-change"]
        defaults.job-script = "./.ci/build.sh"
        needs = []
        defaults.ctest-args = "-L nightly -E 's_test|s_zombies' -j 8"

        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        platform = "ubuntu-24.04"
        """,
    )
    scripts = [
        s["run"] for job in yaml.safe_load(rendered)["jobs"].values() for s in job.get("steps", []) if "run" in s
    ]
    assert not [r for r in scripts if "${{ matrix" in r or "toJSON(matrix)" in r]


_GATE_UPSTREAM: Final = """
    [[trigger-downstream]]
    repo = "org/b"
    ref = "main"
    [matrix.build]
    triggers = ["upstream-change"]
    defaults.job-script = "./.ci/build.sh"
    needs = []
    [[matrix.build.include]]
    runs-on = "ubuntu-latest"
"""

_GATE_CONSUMER: Final = """
    [[deps]]
    repo = "org/a"
    package = "a"
    ref = "main"
    compiler-inputs = []
    [matrix.build]
    triggers = ["upstream-change"]
    defaults.job-script = "./.ci/build.sh"
    needs = ["a/build"]
    [[matrix.build.include]]
    runs-on = "ubuntu-latest"
"""


def _render_gate(tmp_path: Path, upstream: str) -> dict[Any, Any]:
    write_repo(tmp_path, "a", upstream)
    write_repo(tmp_path, "b", _GATE_CONSUMER)
    doc: dict[Any, Any] = yaml.safe_load(_orch(tmp_path))
    return doc


def test_downstream_gate_fronts_every_job(tmp_path: Path) -> None:
    """Including report-start and report-ci-failure: an opted-out PR posts no status."""
    doc = _render_gate(tmp_path, _GATE_UPSTREAM)

    assert doc["jobs"]["label-gate"]["outputs"] == {
        "run": "${{ steps.gate.outputs.run }}",
        "depth": "${{ steps.gate.outputs.depth }}",
        "quarantined": "${{ steps.gate.outputs.quarantined }}",
    }
    assert doc["jobs"]["label-gate"]["if"] == "needs.context.outputs.hpc-only != 'true'", (
        "no CI-success condition: report-ci-failure needs the gate on the failure path"
    )
    assert "if" not in doc["jobs"]["context"]
    for jid, job in doc["jobs"].items():
        # context runs first: the gate looks its PR up by the commit context resolves.
        if jid in ("label-gate", "context", "ci-approval"):
            continue
        assert "label-gate" in job["needs"], jid
        # Index syntax: `needs.label-gate` would parse the hyphen as minus.
        assert "needs['label-gate'].outputs.run == 'true'" in job["if"], jid


def test_downstream_gate_delegates_the_verdict_to_the_shared_action(tmp_path: Path) -> None:
    """The label scheme is the action's own default, the same in every repo."""
    doc = _render_gate(tmp_path, _GATE_UPSTREAM)

    steps = doc["jobs"]["label-gate"]["steps"]
    assert not any("run" in s for s in steps)
    gate = next(s for s in steps if s.get("id") == "gate")
    assert gate["uses"] == "ecmwf/ci-infrastructure/actions/should-downstream-run@main"
    assert gate["with"] == {
        "sha": "${{ needs.context.outputs.head-sha }}",
        "pull-request": "${{ needs.context.outputs.pull-request }}",
        "level": "${{ inputs.level }}",
    }


@pytest.mark.parametrize(
    ("jid", "step_id", "permissions"),
    [
        ("label-gate", "gate", {"pull-requests": "read"}),
        ("context", "ctx", {"actions": "read", "pull-requests": "read"}),
    ],
)
def test_reads_its_own_repo_with_the_plain_token(
    tmp_path: Path, jid: str, step_id: str, permissions: dict[str, str]
) -> None:
    """An App token 403s on a non-public repo's PRs; github.token does not."""
    job = _render_gate(tmp_path, _GATE_UPSTREAM)["jobs"][jid]

    assert job["permissions"] == permissions
    assert not any("create-github-app-token" in s.get("uses", "") for s in job["steps"])
    step = next(s for s in job["steps"] if s.get("id") == step_id)
    assert "token" not in step["with"]


@pytest.mark.parametrize("jid", ["report-start", "report-ci-failure", "report-result"])
def test_status_jobs_post_to_their_own_repo_with_the_plain_token(tmp_path: Path, jid: str) -> None:
    job = _render_gate(tmp_path, _GATE_UPSTREAM)["jobs"][jid]

    assert job["permissions"] == {"statuses": "write"}
    assert not any("create-github-app-token" in s.get("uses", "") for s in job["steps"])
    (step,) = job["steps"]
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}"}


def test_validate_reads_sibling_repos_with_the_reader(tmp_path: Path) -> None:
    """validate reads sibling repos, which github.token cannot."""
    job = _render_gate(tmp_path, _GATE_UPSTREAM)["jobs"]["validate"]

    [mint] = [s for s in job["steps"] if s.get("id") == "mint"]
    assert mint["uses"] == "ecmwf/ci-infrastructure/actions/mint-token@main"
    assert mint["with"]["client-id"] == "${{ vars.CI_READER_APP_CLIENT_ID }}"
    assert mint["with"]["repositories"] == "*"
    assert "permissions" not in job


def test_ci_approval_gate_fronts_every_job(tmp_path: Path) -> None:
    """The same gate as ci.yml: the pull_request trigger reaches our runners."""
    doc = _render_gate(tmp_path, _GATE_UPSTREAM)

    assert doc["jobs"]["ci-approval"] == {
        "runs-on": "ubuntu-slim",
        "permissions": {"contents": "read"},
        "steps": [{"uses": "ecmwf/ci-infrastructure/actions/require-ci-approval@main"}],
    }
    for jid, job in doc["jobs"].items():
        if jid != "ci-approval":
            assert job["needs"][0] == "ci-approval", jid


def test_generated_orchestrator_passes_check_ci_approval(tmp_path: Path) -> None:
    write_repo(tmp_path, "a", _GATE_UPSTREAM)
    write_repo(tmp_path, "b", _GATE_CONSUMER)
    workflow = tmp_path / ".github" / "workflows" / "trigger-downstream.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(_orch(tmp_path))
    assert check_ci_approval.check(workflow) == []


def test_the_label_filter_sits_only_on_the_label_gate_job(tmp_path: Path) -> None:
    """A job skipped by `if:` reports Success, so work jobs read label-gate's output."""
    doc = _render_gate(tmp_path, _GATE_UPSTREAM)

    for jid, job in doc["jobs"].items():
        if jid != "context":
            assert "github.event.label" not in (job.get("if") or ""), jid


def test_the_commit_comes_from_the_context_job_everywhere(tmp_path: Path) -> None:
    """Only the concurrency key (which cannot see `needs`) reads the commit from the event."""
    write_repo(tmp_path, "a", _GATE_UPSTREAM)
    write_repo(tmp_path, "b", _GATE_CONSUMER)
    orch = _orch(tmp_path)

    doc: dict[str, Any] = yaml.safe_load(orch)
    assert (
        doc["concurrency"]["group"] == "trigger-downstream-runner-"
        "${{ github.event.workflow_run.head_sha || inputs.pull-request }}"
    )
    assert orch.count("github.event.workflow_run") == 1

    ctx = doc["jobs"]["context"]
    assert ctx["needs"] == ["ci-approval"]
    assert sorted(ctx["outputs"]) == [
        "ci-conclusion",
        "ci-run-id",
        "ci-summary",
        "ci-url",
        "head-branch",
        "head-sha",
        "hpc-only",
        "pull-request",
    ]
    resolve = next(s for s in ctx["steps"] if s.get("id") == "ctx")
    assert resolve["uses"] == "ecmwf/ci-infrastructure/actions/resolve-dispatch-context@main"


def _pkg(compiler_inputs: str, legs: str, publishes: bool = True) -> str:
    return f"""
        [package]
        visibility = "private"
        name = "a"
        prefix = "a"
        repo = "org/a"
        compiler-inputs = {compiler_inputs}

        [matrix.build]
        defaults.job-script = "./.ci/build.sh"
        {"" if publishes else "publishes = false"}
        {legs}
        """


_SCHEDULING_ONLY_LEGS: Final = """
        [[matrix.build.include]]
        cxx-compiler = "g++-13"
        build-type = "Release"
        runs-on = "arc"
        container = "img-a:1"
        platform = "ubuntu-24.04"

        [[matrix.build.include]]
        cxx-compiler = "g++-13"
        build-type = "Release"
        runs-on = "ubuntu-24.04"
        platform = "{host_platform}"
        """


@pytest.mark.parametrize(
    ("manifest", "match"),
    [
        pytest.param(
            _pkg('["cxx-compiler"]', _SCHEDULING_ONLY_LEGS.format(host_platform="ubuntu-24.04")),
            "same artifact identity",
            id="differ-only-in-runs-on-and-container",
        ),
        pytest.param(
            _pkg('["cxx-compiler"]', _SCHEDULING_ONLY_LEGS.format(host_platform="gh-ubuntu-24.04")),
            None,
            id="distinct-platform",
        ),
        pytest.param(
            _pkg('["cxx-compiler"]', _SCHEDULING_ONLY_LEGS.format(host_platform="ubuntu-24.04"), publishes=False),
            None,
            id="non-publishing-kind-may-collide",
        ),
        pytest.param(
            _pkg(
                '["cxx-compiler"]',
                """
        [[matrix.build.include]]
        cxx-compiler = "g++-8"
        build-type = "Release"
        platform = "hpc-atos-gnu"
        modules = ["load gcc/old"]
        cc = "gcc"

        [[matrix.build.include]]
        cxx-compiler = "g++-8"
        build-type = "Release"
        platform = "hpc-atos-gnu"
        modules = ["load gcc/11"]
        cc = "gcc"
        """,
            ),
            "(?s)same artifact identity.*differ only in.*modules",
            id="differ-only-in-toolchain-keys",
        ),
        pytest.param(
            _pkg(
                "[]",
                """
        [[matrix.build.include]]
        build-type = "Release"
        platform = "hpc-atos-gnu"
        build-script = "./.ci/hpc/build-gnu.sh"

        [[matrix.build.include]]
        build-type = "Release"
        platform = "hpc-atos-gnu"
        build-script = "./.ci/hpc/build-geo.sh"
        """,
            ),
            "same artifact identity",
            id="differ-only-in-a-free-field",
        ),
        pytest.param(
            _pkg(
                "[]",
                """
        [[matrix.build.include]]
        build-type = "Release"
        platform = "hpc-atos-gnu"
        modules = ["load prgenv/gnu"]

        [[matrix.build.include]]
        build-type = "Release"
        platform = "hpc-atos-intel"
        modules = ["load prgenv/intel-llvm"]
        """,
            ),
            None,
            id="toolchains-distinguished-by-platform",
        ),
        pytest.param(
            _pkg(
                '["cxx-compiler"]',
                """
        [[matrix.build.include]]
        cxx-compiler = "g++-8"
        build-type = "Release"
        platform = "hpc-atos-gnu"

        [[matrix.build.include]]
        cxx-compiler = "g++-8"
        build-type = "Release"
        platform = "hpc-atos-gnu"
        options = "eckit-geo"
        """,
            ),
            None,
            id="options-alone-distinguish",
        ),
        pytest.param(
            _pkg(
                "[]",
                """
        [[matrix.build.include]]
        platform = "ubuntu-24.04"

        [[matrix.build.include]]
        build-type = "Release"
        platform = "ubuntu-24.04"
        """,
            ),
            "same artifact identity",
            id="absent-build-type-is-release",
        ),
    ],
)
def test_leg_artifact_identity(tmp_path: Path, manifest: str, match: str | None) -> None:
    """Checked by the shared schema, so resolve-deps rejects such a manifest as the generator does."""
    write_repo(tmp_path, "a", manifest)
    if match is None:
        validate_graph(parse_all(tmp_path))
    else:
        with pytest.raises(SchemaError, match=match):
            parse_all(tmp_path)
        with pytest.raises(ValueError, match=match):
            resolve_parse_manifest((tmp_path / "a" / ".ci" / "manifest.toml").read_text())


_PRODUCER: Final = """
[[trigger-downstream]]
repo = "org/b"
ref = "main"
[matrix.build]
triggers = ["upstream-change"]
defaults.job-script = "./.ci/build.sh"
[[matrix.build.include]]
platform = "p"
[matrix.build-hpc]
triggers = ["upstream-change"]
execution = "hpc-atos"
defaults.job-script = "./.ci/hpc/build.sh"
[[matrix.build-hpc.include]]
platform = "hpc-p"
"""

_CONSUMER: Final = """
[[deps]]
repo = "org/a"
package = "a"
ref = "main"
compiler-inputs = []
[matrix.build]
triggers = ["upstream-change"]
defaults.job-script = "./.ci/build.sh"
{needs}
[[matrix.build.include]]
platform = "p"
[matrix.build-hpc]
triggers = ["upstream-change"]
execution = "hpc-atos"
defaults.job-script = "./.ci/hpc/build.sh"
[[matrix.build-hpc.include]]
platform = "hpc-p"
[matrix.test]
reuse-matrix = "build"
needs = ["build"]
"""


def _derived(
    tmp_path: Path, consumer: str = _CONSUMER.format(needs=""), producer: str = _PRODUCER
) -> dict[str, list[str]]:
    write_repo(tmp_path, "a", producer)
    write_repo(tmp_path, "b", consumer)
    manifests = parse_all(tmp_path)
    derive_cross_repo_needs(manifests)
    validate_graph(manifests)
    b = next(m for m in manifests if m.package_name == "b")
    return {k: list(mk.needs) for k, mk in b.matrices.items()}


def test_cross_repo_needs_are_derived_per_lane_from_deps(tmp_path: Path) -> None:
    assert _derived(tmp_path) == {"build": ["a/build"], "build-hpc": ["a/build-hpc"], "test": ["build"]}


@pytest.mark.parametrize(
    ("predicate", "expected"),
    [
        ('unless = { execution = "hpc-atos" }', {"build": ["a/build"], "build-hpc": [], "test": ["build"]}),
        ('when = { execution = "hpc-atos" }', {"build": [], "build-hpc": ["a/build-hpc"], "test": ["build"]}),
        # a field other than the lane is only known at run time, so the need stays
        (
            'unless = { execution = "hpc-atos", options = "x" }',
            {"build": ["a/build"], "build-hpc": ["a/build-hpc"], "test": ["build"]},
        ),
    ],
)
def test_a_dep_scoped_out_of_a_lane_is_not_needed_there(
    tmp_path: Path, predicate: str, expected: dict[str, list[str]]
) -> None:
    consumer = _CONSUMER.format(needs="").replace("compiler-inputs = []\n", f"compiler-inputs = []\n{predicate}\n", 1)
    assert _derived(tmp_path, consumer) == expected


def test_a_package_list_derives_one_need_per_producer_kind(tmp_path: Path) -> None:
    consumer = _CONSUMER.format(needs="").replace('package = "a"', 'package = ["a"]', 1)
    assert _derived(tmp_path, consumer)["build"] == ["a/build"]


def test_explicit_cross_repo_needs_are_kept(tmp_path: Path) -> None:
    assert _derived(tmp_path, _CONSUMER.format(needs='needs = ["a/build-hpc"]'))["build"] == ["a/build-hpc"]


def test_a_producer_that_does_not_trigger_us_is_not_needed(tmp_path: Path) -> None:
    producer = _PRODUCER.replace('[[trigger-downstream]]\nrepo = "org/b"\nref = "main"\n', "")
    assert _derived(tmp_path, producer=producer)["build"] == []


def test_two_producer_kinds_for_one_dep_need_an_explicit_choice(tmp_path: Path) -> None:
    producer = (
        _PRODUCER
        + """
[matrix.build-debug]
triggers = ["upstream-change"]
defaults.job-script = "./.ci/build.sh"
[[matrix.build-debug.include]]
platform = "p"
build-type = "Debug"
"""
    )
    with pytest.raises(SchemaError, match="cannot derive its needs on 'a'"):
        _derived(tmp_path, producer=producer)


def _diamond(tmp_path: Path, exclude: str = "") -> None:
    """a triggers b and c; c also depends on b, so b is level 1 and c level 2."""
    kind = """
    [matrix.build]
    triggers = ["upstream-change"]
    defaults.job-script = "./.ci/build.sh"
    needs = {needs}
    [[matrix.build.include]]
    platform = "p"
    """
    dep = """
    [[deps]]
    repo = "org/{0}"
    package = "{0}"
    ref = "main"
    compiler-inputs = []
    """
    trigger = """
    [[trigger-downstream]]
    repo = "org/{0}"
    ref = "main"
    """
    write_repo(tmp_path, "a", trigger.format("b") + trigger.format("c") + exclude + kind.format(needs="[]"))
    write_repo(tmp_path, "b", dep.format("a") + trigger.format("c") + kind.format(needs='["a/build"]'))
    write_repo(tmp_path, "c", dep.format("a") + dep.format("b") + kind.format(needs='["a/build", "b/build"]'))


def test_a_quarantined_consumer_is_skipped_with_everything_below_it(tmp_path: Path) -> None:
    """b's job is gated on the quarantine; c needs b's job to succeed, so it is skipped with it."""
    _diamond(tmp_path)
    jobs = yaml.safe_load(_orch(tmp_path))["jobs"]
    for jid in ("b", "c"):
        assert f"!contains(needs['label-gate'].outputs.quarantined, ',{jid},')" in jobs[jid]["if"]
    assert "needs['b'].result == 'success'" in jobs["c"]["if"]
    assert "quarantined" not in jobs["validate"]["if"]


def test_consumer_jobs_run_up_to_the_labelled_level(tmp_path: Path) -> None:
    _diamond(tmp_path)
    jobs = yaml.safe_load(_orch(tmp_path))["jobs"]
    for jid, level in (("b", 1), ("c", 2)):
        assert (
            f"(needs['label-gate'].outputs.depth == 'all' || needs['label-gate'].outputs.depth >= {level})"
            in jobs[jid]["if"]
        )
    assert "depth" not in jobs["validate"]["if"]


def test_the_final_status_names_a_partial_run(tmp_path: Path) -> None:
    _diamond(tmp_path)
    run = yaml.safe_load(_orch(tmp_path))["jobs"]["report-result"]["steps"][0]["run"]
    assert "depth=\"${{ needs['label-gate'].outputs.depth }}\"" in run
    assert 'scope=" (up to level $depth)"' in run


@pytest.mark.parametrize(
    ("exclude", "kept"),
    [(["c"], ["b"]), (["b"], [])],
    ids=["leaf", "middle-drags-its-dependent"],
)
def test_exclude_drops_the_package_and_its_dependents(tmp_path: Path, exclude: list[str], kept: list[str]) -> None:
    _diamond(tmp_path, exclude=f"[downstream]\nexclude = {json.dumps(exclude)}\n")
    out = _render_orch(tmp_path)
    consumers = [] if out is None else sorted(set(yaml.safe_load(out)["jobs"]) & {"b", "c"})
    assert consumers == kept


def test_an_unknown_exclude_is_an_error(tmp_path: Path) -> None:
    _diamond(tmp_path, exclude='[downstream]\nexclude = ["d"]\n')
    with pytest.raises(SchemaError, match=r"exclude names \['d'\]"):
        _render_orch(tmp_path)


def _generate_gate_repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_repo(tmp_path, "a", _GATE_UPSTREAM)
    write_repo(tmp_path, "b", _GATE_CONSUMER)
    for repo in ("a", "b"):
        monkeypatch.chdir(tmp_path / repo)
        _run(".ci/manifest.toml", check=False, sibling_root=tmp_path)


def test_the_label_gate_comes_with_the_downstream_workflows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pull_request_target: a pull request cannot post its own decision, and a fork's gets posted."""
    _generate_gate_repos(tmp_path, monkeypatch)

    gate = tmp_path / "a" / ".github" / "workflows" / "pr-label-downstream-ci.yml"
    doc = yaml.safe_load(gate.read_text())
    assert doc[True] == {
        "pull_request_target": {"types": ["opened", "reopened", "synchronize", "labeled", "unlabeled"]}
    }
    assert doc["permissions"] == {"statuses": "write", "actions": "write"}
    decision, dispatch = doc["jobs"]["gate"]["steps"]
    # The lanes' own statuses are the required checks, which their orchestrators settle.
    assert decision["uses"] == "ecmwf/ci-infrastructure/actions/post-downstream-decision@main"
    assert decision["with"] == {"contexts": "downstream/runner", "no-consumers": "downstream/hpc-atos"}
    # A level label starts the lanes that exist; their runs do not list on the pull request.
    assert dispatch["uses"] == "ecmwf/ci-infrastructure/actions/dispatch-downstream@main"
    assert dispatch["with"]["workflows"] == "trigger-downstream.yml"
    assert check_ci_approval.check(gate) == []


def test_every_repo_lists_its_sync_branch_prs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Payload only, under pull_request_target; never on `edited`, which its own edits would cause."""
    _generate_gate_repos(tmp_path, monkeypatch)

    for repo in ("a", "b"):
        wf = tmp_path / repo / ".github" / "workflows" / "pr-sync-branch.yml"
        doc = yaml.safe_load(wf.read_text())
        assert doc[True] == {"pull_request_target": {"types": ["opened", "reopened", "closed"]}}
        job = doc["jobs"]["list"]
        assert job["if"] == (
            "(startsWith(github.head_ref, 'sync/') || startsWith(github.head_ref, 'feature/')) "
            "&& github.event.pull_request.head.repo.full_name == github.repository"
        )
        (step,) = job["steps"]
        assert step["uses"] == "ecmwf/ci-infrastructure/actions/sync-branch-prs@main"
        assert step["with"] == {
            "client-id": "${{ vars.CI_SYNCED_PR_LINKS_APP_CLIENT_ID }}",
            "app-private-key": "${{ secrets.CI_SYNCED_PR_LINKS_APP_PRIVATE_KEY }}",
        }
        assert check_ci_approval.check(wf) == []


def test_a_repo_without_consumers_passes_every_lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The required `downstream/<lane>` checks need no label there, and no re-applied rules once consumers come."""
    write_repo(
        tmp_path,
        "b",
        """
        [matrix.build]
        defaults.job-script = "./.ci/build.sh"
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    gate = tmp_path / "b" / ".github" / "workflows" / "pr-label-downstream-ci.yml"
    gate.parent.mkdir(parents=True)
    gate.write_text("name: stale\n")
    monkeypatch.chdir(tmp_path / "b")
    _run(".ci/manifest.toml", check=False, sibling_root=tmp_path)
    doc = yaml.safe_load(gate.read_text())
    assert doc["permissions"] == {"statuses": "write"}
    (decision,) = doc["jobs"]["gate"]["steps"]
    assert decision["with"] == {"no-consumers": "downstream/runner downstream/hpc-atos"}
    assert check_ci_approval.check(gate) == []


def _render_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repos: tuple[str, ...] = ("a", "b")) -> None:
    for repo in repos:
        monkeypatch.chdir(tmp_path / repo)
        _run(".ci/manifest.toml", check=False, sibling_root=tmp_path)


def test_the_regenerate_bot_knows_every_generated_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """regenerate-repos.yml copies and deletes only GENERATED_WORKFLOWS."""
    _make_chain_ab(tmp_path, hpc=True)
    _render_all(tmp_path, monkeypatch)
    written = {p.name for repo in ("a", "b") for p in (tmp_path / repo / ".github" / "workflows").iterdir()}
    assert written <= set(GENERATED_WORKFLOWS)
    assert "trigger-downstream-hpc-atos.yml" in written


def test_hpc_legs_come_with_the_hpc_label_workflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Label changes and CI completions; the CI of a push has no labels to act on."""
    _make_chain_ab(tmp_path, hpc=True)
    _render_all(tmp_path, monkeypatch)

    path = tmp_path / "a" / ".github" / "workflows" / "pr-label-hpc-ci.yml"
    doc = yaml.safe_load(path.read_text())
    assert doc[True] == {
        "pull_request_target": {"types": ["labeled", "unlabeled"]},
        "workflow_run": {"workflows": ["CI"], "types": ["completed"]},
    }
    assert doc["permissions"] == {"statuses": "write", "actions": "read", "pull-requests": "read"}
    gate = doc["jobs"]["gate"]
    assert "github.event.workflow_run.event != 'push'" in gate["if"]
    assert "github.event.workflow_run.event != 'schedule'" in gate["if"]
    assert "run-hpc-ci" in gate["if"] and "hpc-ci-not-needed" in gate["if"]
    (step,) = gate["steps"]
    assert step["uses"] == "ecmwf/ci-infrastructure/actions/hpc-label-decision@main"
    assert step["with"] == {
        "client-id": "${{ vars.CI_DISPATCHER_APP_CLIENT_ID }}",
        "app-private-key": "${{ secrets.CI_DISPATCHER_APP_PRIVATE_KEY }}",
        "enabled": "${{ vars.HPC_CI_ENABLED }}",
    }
    assert check_ci_approval.check(path) == []


def test_every_repo_retries_its_failed_nightly_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_chain_ab(tmp_path)
    _render_all(tmp_path, monkeypatch)

    for repo in ("a", "b"):
        path = tmp_path / repo / ".github" / "workflows" / "retry-nightly.yml"
        doc = yaml.safe_load(path.read_text())
        assert doc[True] == {"workflow_run": {"workflows": ["CI"], "types": ["completed"]}}
        # retry-scheduled-run reads the branch head with github.token.
        assert doc["permissions"] == {"contents": "read"}
        retry = doc["jobs"]["retry"]
        assert retry["if"] == (
            "github.event.workflow_run.event == 'schedule' && github.event.workflow_run.conclusion == 'failure' "
            "&& github.event.workflow_run.run_attempt <= 2"
        )
        (step,) = retry["steps"]
        assert step["uses"] == "ecmwf/ci-infrastructure/actions/retry-scheduled-run@main"
        assert step["with"] == {
            "client-id": "${{ vars.CI_DISPATCHER_APP_CLIENT_ID }}",
            "app-private-key": "${{ secrets.CI_DISPATCHER_APP_PRIVATE_KEY }}",
        }
        assert check_ci_approval.check(path) == []


def test_no_hpc_legs_no_hpc_label_workflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_chain_ab(tmp_path)
    _render_all(tmp_path, monkeypatch)
    assert not (tmp_path / "a" / ".github" / "workflows" / "pr-label-hpc-ci.yml").exists()


def test_the_hpc_lane_decision_follows_the_hpc_labels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_chain_ab(tmp_path, hpc=True)
    _render_all(tmp_path, monkeypatch)

    doc = yaml.safe_load((tmp_path / "a" / ".github" / "workflows" / "pr-label-downstream-ci.yml").read_text())
    decision = doc["jobs"]["gate"]["steps"][0]
    assert decision["with"] == {"contexts": "downstream/runner", "hpc-contexts": "downstream/hpc-atos"}


@pytest.mark.parametrize(("lane", "skips"), [(EXECUTION_RUNNER, True), (EXECUTION_HPC_ATOS, False)])
def test_only_the_runner_lane_skips_an_hpc_only_rerun(tmp_path: Path, lane: Execution, skips: bool) -> None:
    """The HPC lane is what the re-run is for; the runner lane's result is the earlier attempt's."""
    _make_chain_ab(tmp_path, hpc=True)
    gate = yaml.safe_load(_orch(tmp_path, lane))["jobs"]["label-gate"]
    assert (gate.get("if") == "needs.context.outputs.hpc-only != 'true'") is skips


def test_run_default_reaches_the_decision_the_dispatch_and_the_lanes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without it the generated workflows are unchanged, so every other repo still needs a label."""
    write_repo(tmp_path, "a", _GATE_UPSTREAM + '    [downstream]\n    run-default = "all"\n')
    write_repo(tmp_path, "b", _GATE_CONSUMER)
    for repo in ("a", "b"):
        monkeypatch.chdir(tmp_path / repo)
        _run(".ci/manifest.toml", check=False, sibling_root=tmp_path)

    workflows = tmp_path / "a" / ".github" / "workflows"
    decision, dispatch = yaml.safe_load((workflows / "pr-label-downstream-ci.yml").read_text())["jobs"]["gate"]["steps"]
    assert decision["with"]["default-level"] == "all"
    assert dispatch["with"]["default-level"] == "all"
    gate = yaml.safe_load((workflows / "trigger-downstream.yml").read_text())["jobs"]["label-gate"]
    assert gate["steps"][0]["with"]["default-level"] == "all"


def test_downstream_runner_resolves_each_called_consumer_once_upstream_first(tmp_path: Path) -> None:
    """One resolve against one set of commits: a merge during the run cannot split the tree."""
    _make_chain_abc(tmp_path)
    jobs = yaml.safe_load(_orch(tmp_path))["jobs"]
    resolve = jobs["resolve"]
    ids = [s["id"] for s in resolve["steps"] if s.get("id", "").startswith("r-")]
    assert ids == ["r-b", "r-c"]
    for step in (s for s in resolve["steps"] if s.get("id") in ids):
        assert step["with"]["pin"] == "${{ env.PINS }}"
        assert step["with"]["expected-artifacts"] == "${{ env.EXPECTED }}"
        assert step["continue-on-error"] is True
    assert resolve["steps"][1]["env"]["CI_RUN_ID"] == "${{ needs.context.outputs.ci-run-id }}"
    assert resolve["outputs"]["c"] == "${{ steps.r-c.outcome == 'success' && steps.r-c.outputs.json || '' }}"

    c = jobs["c"]
    assert "resolve" in c["needs"]
    assert c["with"]["resolved"] == "${{ needs.resolve.outputs.c }}"
    assert c["with"]["resolved-ref"] == "${{ needs.resolve.outputs.c-ref }}"
    assert c["with"]["pin"] == "${{ needs.resolve.outputs.pins }}"


def test_dispatched_consumer_is_not_resolved_in_the_public_run_but_gets_the_pins(tmp_path: Path) -> None:
    _make_chain_ab(tmp_path, a_vis="public", b_vis="private")
    jobs = yaml.safe_load(_orch(tmp_path))["jobs"]
    assert not [s for s in jobs["resolve"]["steps"] if s.get("id") == "r-b"]
    dispatch = next(s for s in jobs["b"]["steps"] if "dispatch-and-wait" in s.get("uses", ""))
    assert dispatch["with"]["pin"] == "${{ needs.resolve.outputs.pins }}"


def test_consumer_takes_the_downstream_runners_resolve_or_resolves_itself(tmp_path: Path) -> None:
    write_repo(
        tmp_path,
        "a",
        """
        [[trigger-downstream]]
        repo = "org/b"
        ref = "main"
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = []
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    write_repo(
        tmp_path,
        "b",
        """
        [[deps]]
        repo = "org/a"
        package = "a"
        ref = "main"
        compiler-inputs = []
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["a/build"]
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        [matrix.test]
        triggers = ["upstream-change"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["build"]
        [[matrix.test.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    doc = yaml.safe_load(_consumer(tmp_path, "b"))
    for trigger in ("workflow_call", "workflow_dispatch"):
        assert {"resolved", "resolved-ref", "pin"} <= set(doc[True][trigger]["inputs"])
    resolve, test = doc["jobs"]["resolve"], doc["jobs"]["b__test"]
    assert resolve["if"].endswith(" && !inputs.resolved")
    assert resolve["outputs"] == {
        "ref": "${{ steps.r.outputs.own-sha }}",
        "json": "${{ steps.r.outputs.json }}",
        "dispatch-plans": "${{ steps.r.outputs.dispatch-plans }}",
    }
    assert test["needs"] == ["resolve", "rebuild-producers", "b__build"]
    assert test["if"].startswith("${{ !failure() && !cancelled() && (")
    assert test["if"].endswith(" && needs.b__build.result == 'success' }}")
    assert test["strategy"]["matrix"] == "${{ fromJSON(inputs.resolved || needs.resolve.outputs.json)['test'] }}"
    checkout = next(s for s in test["steps"] if s.get("uses") == "actions/checkout@v6")
    assert checkout["with"]["ref"] == "${{ inputs.resolved-ref || needs.resolve.outputs.ref }}"


_STUB_DOWNLOAD: Final = """#!/bin/bash
# gh run download <id> --repo <repo> --name resolved-pins --dir <dir>
[ "$3" = 7 ] || exit 1
mkdir -p "$9"
printf '%s\\n' "$PINS_TXT" > "$9/pins.txt"
"""


@pytest.mark.parametrize(
    ("run_id", "expected"),
    [
        ("7", f"o/up@{'c' * 40} o/eckit@{'b' * 40}"),
        ("9", f"o/up@{'c' * 40}"),
        ("", f"o/up@{'c' * 40}"),
    ],
)
def test_downstream_pins_start_from_the_commits_the_upstream_ci_resolved(
    tmp_path: Path, run_id: str, expected: str
) -> None:
    """The commit under test stays the context's; malformed pins are dropped; no artifact pins it alone."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(_STUB_DOWNLOAD)
    (bin_dir / "gh").chmod(0o755)
    env_file = tmp_path / "env"
    env_file.touch()
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "o/up",
        "HEAD_SHA": "c" * 40,
        "CI_RUN_ID": run_id,
        "RUNNER_TEMP": str(tmp_path / "tmp"),
        "GITHUB_ENV": str(env_file),
        "PINS_TXT": f"o/up@{'a' * 40} o/eckit@{'b' * 40} bad o/other@main",
    }
    subprocess.run(["bash", "-c", _START_PINS_SCRIPT], env=env, check=True)
    assert env_file.read_text().splitlines() == [f"PINS={expected}", "EXPECTED="]


def test_resolve_holds_the_reader_key_and_the_dispatcher_key_sits_in_its_own_job(tmp_path: Path) -> None:
    _make_chain_abc(tmp_path)
    jobs = yaml.safe_load(_consumer(tmp_path, "c"))["jobs"]
    [mint] = [s for s in jobs["resolve"]["steps"] if s.get("id") == "mint"]
    assert mint["uses"] == "ecmwf/ci-infrastructure/actions/mint-token@main"
    assert mint["with"]["client-id"] == "${{ vars.CI_READER_APP_CLIENT_ID }}"
    assert mint["with"]["repositories"] == "a,b,c"
    [r] = [s for s in jobs["resolve"]["steps"] if s.get("id") == "r"]
    assert r["with"]["rebuild-missing"] == "true"
    assert "client-id" not in r["with"]
    rebuild = jobs["rebuild-producers"]
    assert rebuild["needs"] == ["resolve"]
    assert not any("checkout" in s.get("uses", "") for s in rebuild["steps"])
    step = rebuild["steps"][0]
    assert step["uses"] == "ecmwf/ci-infrastructure/actions/dispatch-producers@main"
    assert step["with"]["repositories"] == "a,b,c"
    assert step["with"]["client-id"] == "${{ vars.CI_DISPATCHER_APP_CLIENT_ID }}"


def test_a_rebuild_request_waits_for_its_upstreams_before_the_legs_take_a_runner(tmp_path: Path) -> None:
    """Not `test`, which needs this repo's `build`: that starts only after the wait."""
    _make_chain_abc(tmp_path)
    write_repo(
        tmp_path,
        "b",
        """
        [[deps]]
        repo = "org/a"
        package = "a"
        ref = "main"
        compiler-inputs = []
        [[trigger-downstream]]
        repo = "org/c"
        ref = "main"
        [matrix.build]
        triggers = ["upstream-change", "rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        [[matrix.build.include]]
        runs-on = "ubuntu-latest"
        [matrix.test]
        triggers = ["rebuild-request"]
        defaults.job-script = "./.ci/build.sh"
        needs = ["build"]
        [[matrix.test.include]]
        runs-on = "ubuntu-latest"
        [matrix.check]
        triggers = ["upstream-change"]
        defaults.job-script = "./.ci/build.sh"
        [[matrix.check.include]]
        runs-on = "ubuntu-latest"
        """,
    )
    jobs = yaml.safe_load(_consumer(tmp_path, "b"))["jobs"]
    rebuild = jobs["rebuild-producers"]
    assert rebuild["runs-on"] == "ubuntu-latest"
    dispatch, mint, wait = rebuild["steps"]
    assert dispatch["uses"].endswith("/dispatch-producers@main")
    assert mint["id"] == "mint"
    assert wait["uses"] == "ecmwf/ci-infrastructure/actions/wait-for-deps@main"
    assert wait["with"]["matrix"] == "${{ needs.resolve.outputs.json }}"
    assert wait["with"]["kinds"] == "build"
    assert mint["if"] == wait["if"] == "inputs.rebuild-request"
    assert "rebuild-producers" in jobs["b__build"]["needs"]


def test_a_repo_without_deps_has_nothing_to_wait_for(tmp_path: Path) -> None:
    _make_chain_abc(tmp_path)
    assert "wait-for-deps" not in _consumer(tmp_path, "a")


def test_orchestrator_merges_the_plans_and_called_consumers_wait_for_the_rebuilds(tmp_path: Path) -> None:
    _make_chain_abc(tmp_path)
    jobs = yaml.safe_load(_orch(tmp_path))["jobs"]
    [mint] = [s for s in jobs["resolve"]["steps"] if s.get("id") == "mint"]
    assert mint["with"]["client-id"] == "${{ vars.CI_READER_APP_CLIENT_ID }}"
    assert mint["with"]["repositories"] == "a,b,c"
    [plans] = [s for s in jobs["resolve"]["steps"] if s.get("id") == "plans"]
    assert "jq -cs 'add // []'" in plans["run"]
    assert jobs["resolve"]["outputs"]["dispatch-plans"] == "${{ steps.plans.outputs.dispatch-plans }}"
    assert "rebuild-producers" in jobs["c"]["needs"]
    assert "!cancelled() && !failure()" in jobs["c"]["if"]
    assert "needs['b'].result == 'success'" in jobs["c"]["if"]
    assert "needs['label-gate'].outputs.run == 'true'" in jobs["c"]["if"]
