# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from conftest import parse_all, write_repo

from ci_infrastructure import deploy, s3_store
from ci_infrastructure._errors import CIError
from ci_infrastructure._github_api import ManifestSchemaError
from ci_infrastructure.ci_yml import render_ci_workflow
from ci_infrastructure.deploy_yml import render_deploy_workflow
from ci_infrastructure.generate_downstream_ci import DEPLOY_TARGETS, GENERATED_WORKFLOWS, deploy_workflow
from ci_infrastructure.manifest import validate

_HPC = """
[package]
name = "a"
repo = "org/a"
visibility = "private"
ci-schedule = false
compiler-inputs = ["cxx-compiler"]

[matrix.build]
defaults.job-script = "./.ci/build.sh.j2"
[[matrix.build.include]]
runs-on = "ubuntu-latest"
platform = "linux"
cxx-compiler = "g++"

[matrix.build-hpc]
execution = "hpc-atos"
defaults.job-script = "./.ci/hpc/build.sh.j2"
defaults.runs-on = "hpc"
defaults.site = "hpc-batch"
[[matrix.build-hpc.include]]
platform = "hpc-atos-gnu"
cxx-compiler = "g++-8"
[[matrix.build-hpc.include]]
platform = "hpc-atos-intel"
cxx-compiler = "icpx-2025.3.1"
"""
_DEPLOY = '\n[deploy.atos]\nlegs = [{cxx-compiler = "icpx-2025.3.1"}]\n'
_ARTIFACT = '\n[deploy.artifact]\nlegs = [{cxx-compiler = "g++"}]\n'


def _manifest(text: str) -> Any:
    import tomllib

    return validate(tomllib.loads(text))


def test_deploy_table_defaults() -> None:
    d = _manifest(_HPC + _DEPLOY).deploy.atos
    assert d.kind == "build-hpc"
    assert d.legs == ({"cxx-compiler": ("icpx-2025.3.1",)},)
    assert d.remote_dir == "$SCRATCH/ci-deploy"
    assert d.site is None
    assert d.container.endswith("private-ci-images-atos-deployer/ubuntu24.04-hpc-runner:latest")


@pytest.mark.parametrize(
    ("deploy", "match"),
    [
        ('legs = [{cxx-compiler = "icpx-2025.3.1"}]\nwhere = "x"', "where"),
        ("legs = []", "non-empty list"),
        ('legs = [{cxx-compiler = "nvc++"}]', r"matches 0 legs"),
        ('legs = [{runs-on = "hpc"}]', r"matches 2 legs"),
        ('kind = "build"\nlegs = [{cxx-compiler = "g++"}]', "hpc-atos"),
        ('kind = "nope"\nlegs = [{cxx-compiler = "g++"}]', "names no"),
    ],
)
def test_deploy_table_is_checked(deploy: str, match: str) -> None:
    with pytest.raises(ManifestSchemaError, match=match):
        _manifest(_HPC + "\n[deploy.atos]\n" + deploy + "\n")


def test_artifact_table_takes_any_kind_and_defaults() -> None:
    d = _manifest(_HPC + _ARTIFACT).deploy.artifact
    assert (d.kind, d.retention_days) == ("build", 7)
    assert d.legs == ({"cxx-compiler": ("g++",)},)


@pytest.mark.parametrize(
    ("deploy", "match"),
    [
        ('[deploy.pypi]\nlegs = [{cxx-compiler = "g++"}]', "pypi"),
        ('[deploy.artifact]\nlegs = [{cxx-compiler = "x"}]', r"\[deploy.artifact\].legs\[0\].*matches 0 legs"),
        ('[deploy.artifact]\nlegs = [{cxx-compiler = "g++"}]\nretention-days = 0', "retention-days"),
    ],
)
def test_deploy_targets_are_checked(deploy: str, match: str) -> None:
    with pytest.raises(ManifestSchemaError, match=match):
        _manifest(_HPC + "\n" + deploy + "\n")


def test_a_selector_may_list_values_and_several_fields() -> None:
    d = _manifest(
        _HPC + '\n[deploy.atos]\nlegs = [{cxx-compiler = ["g++-8", "x"], platform = "hpc-atos-gnu"}]\n'
    ).deploy.atos
    assert d.legs == ({"cxx-compiler": ("g++-8", "x"), "platform": ("hpc-atos-gnu",)},)


def _dep(name: str, repo: str) -> dict[str, Any]:
    return {
        "name": name,
        "repo": repo,
        "ref": "develop",
        "sha": "1" * 40,
        "artifact-name": f"{name}-art",
        "cached": False,
        "source": "artifact",
        "install-path": f"$RUNNER_TEMP/install/{name}",
        "platform": "hpc-atos-intel",
        "compiler": "icpx-2025.3.1",
        "build-type": "Release",
        "python-version": "",
        "option": "",
        "producer-kind": "build-hpc",
        "container": "img-eckit",
    }


def _matrices() -> dict[str, Any]:
    legs = []
    for compiler, job in (("g++-8", "hpc-atos-gnu, g++-8"), ("icpx-2025.3.1", "hpc-atos-intel, icpx-2025.3.1")):
        legs.append(
            {
                "cxx-compiler": compiler,
                "site": "hpc-batch",
                "container": "img-a",
                "_resolved": {
                    "job-name": job,
                    "own-sha": "2" * 40,
                    "own-ref": "develop",
                    "own-platform": "hpc-atos-intel",
                    "own-compiler": compiler,
                    "own-build-type": "Release",
                    "own-python": "",
                    "own-option": "",
                    "deps": [_dep("eckit", "org/eckit")],
                    "packages": {"a": {"own-artifact-name": f"a-{compiler}", "install-path": "$RUNNER_TEMP/install/a"}},
                },
            }
        )
    return {"build-hpc": {"include": legs}}


_CONFIG: dict[str, Any] = {
    "target": "atos",
    "kind": "build-hpc",
    "legs": [{"cxx-compiler": ["icpx-2025.3.1"]}],
    "remote-dir": "$SCRATCH/ci-deploy/",
    "site": None,
    "packages": ["a"],
}


def test_the_plan_lists_the_selected_legs_deps_and_own_artifact() -> None:
    [leg] = deploy.plan_legs(_matrices(), _CONFIG, repo="org/a", run_id="42", head_sha="2" * 40)
    assert leg["job-name"] == "hpc-atos-intel, icpx-2025.3.1"
    assert leg["slug"] == "hpc-atos-intel-icpx-2025.3.1"
    assert leg["site"] == "hpc-batch"
    assert leg["remote-dir"] == "$SCRATCH/ci-deploy/a/42/hpc-atos-intel-icpx-2025.3.1"
    assert [d["artifact-name"] for d in leg["deps"]] == ["eckit-art", "a-icpx-2025.3.1"]
    assert all(d["cached"] for d in leg["deps"])
    assert leg["record"]["head-sha"] == "2" * 40
    assert [a["name"] for a in leg["record"]["artifacts"]] == ["eckit", "a"]


def test_deploy_json_records_how_to_build_the_closure_again() -> None:
    [leg] = deploy.plan_legs(_matrices(), _CONFIG, repo="org/a", run_id="42", head_sha="2" * 40)
    record = leg["record"]
    assert (record["kind"], record["container"]) == ("build-hpc", "img-a")
    eckit, own = record["artifacts"]
    assert list(eckit) == [
        "name",
        "repo",
        "sha",
        "tag",
        "artifact-name",
        "install-path",
        "producer-kind",
        "platform",
        "compiler",
        "build-type",
        "python-version",
        "option",
        "container",
    ]
    assert (eckit["repo"], eckit["producer-kind"], eckit["container"]) == ("org/eckit", "build-hpc", "img-eckit")
    assert (own["repo"], own["sha"], own["producer-kind"], own["container"]) == (
        "org/a",
        "2" * 40,
        "build-hpc",
        "img-a",
    )
    assert own["compiler"] == "icpx-2025.3.1"


def test_the_artifact_target_names_an_artifact_instead_of_a_directory() -> None:
    config = {"target": "artifact", "kind": "build-hpc", "legs": [{"cxx-compiler": ["g++-8"]}], "packages": ["a"]}
    [leg] = deploy.plan_legs(_matrices(), config, repo="org/a", run_id="42", head_sha="x")
    assert leg["artifact"] == "deploy-a-42-hpc-atos-gnu-g--8"
    assert "site" not in leg and "remote-dir" not in leg
    assert "Artifact `deploy-a-42-hpc-atos-gnu-g--8`" in deploy.summary([leg], dry_run=True)


def test_a_kind_that_publishes_nothing_deploys_its_deps_only() -> None:
    config = {**_CONFIG, "packages": [], "site": "ac-batch"}
    [leg] = deploy.plan_legs(_matrices(), config, repo="org/a", run_id="1", head_sha="x")
    assert [d["name"] for d in leg["deps"]] == ["eckit"]
    assert leg["site"] == "ac-batch"


def test_an_unresolved_leg_stops_the_plan() -> None:
    matrices = copy.deepcopy(_matrices())
    matrices["build-hpc"]["include"][1]["_resolved"]["error"] = "eckit is not to be had"
    with pytest.raises(CIError, match="did not resolve"):
        deploy.plan_legs(matrices, _CONFIG, repo="org/a", run_id="1", head_sha="x")


def test_check_store_names_the_missing_artifacts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(s3_store, "object_exists", lambda name: name != "eckit-art")
    planned = deploy.plan_legs(_matrices(), _CONFIG, repo="org/a", run_id="1", head_sha="x")
    assert deploy.missing_artifacts(planned) == ["eckit-art"]


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({}, None),
        ({"conclusion": "failure"}, "concluded"),
        ({"head_branch": "feature/x"}, "the branch this deployment runs on"),
        ({"head_repository": {"full_name": "fork/a"}}, "built a branch of"),
        ({"event": "pull_request"}, "started by"),
        ({"path": ".github/workflows/other.yml"}, "is a run of"),
        ({"repository": {"full_name": "fork/a"}}, "belongs to"),
    ],
)
def test_only_a_green_ci_run_of_this_branch_is_deployed(change: dict[str, Any], problem: str | None) -> None:
    run = {
        "path": ".github/workflows/ci.yml",
        "repository": {"full_name": "org/a"},
        "head_branch": "develop",
        "event": "push",
        "conclusion": "success",
        **change,
    }
    problems = deploy.check_run(run, repo="org/a", branch="develop")
    assert (problem is None and not problems) or (problem is not None and problem in " ".join(problems))


def _repo(tmp_path: Path, text: str) -> dict[str, Any]:
    write_repo(tmp_path, "a", text)
    return {m.repo: m for m in parse_all(tmp_path)}


def test_ci_yml_plans_the_deployment_after_the_hpc_legs(tmp_path: Path) -> None:
    by_repo = _repo(tmp_path, _HPC + _DEPLOY)
    jobs = yaml.safe_load(render_ci_workflow(by_repo["org/a"], by_repo))["jobs"]
    dry = jobs["deploy-dry-run-atos"]
    assert dry["needs"] == ["ci-approval", "resolve", "hpc-gate", "build-hpc"]
    assert "checkout" not in json.dumps(dry["steps"])
    [step] = dry["steps"]
    assert step["uses"] == "ecmwf/ci-infrastructure/actions/deploy-plan@main"
    assert json.loads(step["with"]["config"])["packages"] == ["a"]
    assert step["with"]["dry-run"] == "true"
    assert "deploy-dry-run-atos" in jobs["collect-result-hpc"]["needs"]
    assert "deploy-dry-run-atos" not in jobs["ci-result"]["needs"]


def test_the_artifact_dry_run_counts_towards_ci_result(tmp_path: Path) -> None:
    by_repo = _repo(tmp_path, _HPC + _ARTIFACT)
    jobs = yaml.safe_load(render_ci_workflow(by_repo["org/a"], by_repo))["jobs"]
    dry = jobs["deploy-dry-run-artifact"]
    assert dry["needs"] == ["ci-approval", "resolve", "build"]
    assert "if" not in dry
    assert json.loads(dry["steps"][0]["with"]["config"])["target"] == "artifact"
    assert "deploy-dry-run-artifact" in jobs["ci-result"]["needs"]
    assert "deploy-dry-run-artifact" not in jobs["collect-result-hpc"]["needs"]


@pytest.mark.parametrize("target", DEPLOY_TARGETS)
def test_without_deploy_there_is_no_dry_run_and_no_deploy_workflow(tmp_path: Path, target: str) -> None:
    by_repo = _repo(tmp_path, _HPC)
    assert f"deploy-dry-run-{target}" not in yaml.safe_load(render_ci_workflow(by_repo["org/a"], by_repo))["jobs"]
    assert render_deploy_workflow(by_repo["org/a"], by_repo, target) is None


def test_the_deploy_workflow_is_dispatched_and_pushes_as_the_deployer(tmp_path: Path) -> None:
    by_repo = _repo(tmp_path, _HPC + _DEPLOY)
    text = render_deploy_workflow(by_repo["org/a"], by_repo, "atos")
    assert text is not None
    doc = yaml.safe_load(text)
    assert list(doc[True]) == ["workflow_dispatch"]
    plan, job = doc["jobs"]["plan"], doc["jobs"]["deploy"]
    resolve = next(s for s in plan["steps"] if s.get("id") == "r")
    assert resolve["with"]["pin"] == "${{ steps.pins.outputs.pins }}"
    assert resolve["with"]["matrix"] == "build-hpc"
    assert job["environment"] == "hpc-deploy"
    assert job["runs-on"] == "hpc"
    assert job["container"]["credentials"]["username"] == "${{ secrets.ECCR_PULL_ATOS_DEPLOYER_NAME }}"
    uses = [s.get("uses", "") for s in job["steps"]]
    assert any(u.endswith("/push-hpc-tree@main") for u in uses)
    assert not any("remove-hpc-tree" in u for u in uses)


def test_the_artifact_workflow_uploads_the_trees(tmp_path: Path) -> None:
    by_repo = _repo(tmp_path, _HPC + _ARTIFACT)
    text = render_deploy_workflow(by_repo["org/a"], by_repo, "artifact")
    assert text is not None
    doc = yaml.safe_load(text)
    job = doc["jobs"]["deploy"]
    assert job["environment"] == "deploy-artifact"
    assert job["runs-on"] == "ubuntu-latest"
    assert "container" not in job
    [upload] = [s for s in job["steps"] if s.get("uses", "").startswith("actions/upload-artifact@")]
    assert upload["with"]["name"] == "${{ matrix.artifact }}"
    assert upload["with"]["retention-days"] == 7
    assert doc["concurrency"]["group"] == "deploy-artifact"
    assert render_deploy_workflow(by_repo["org/a"], by_repo, "atos") is None


def test_the_deploy_workflows_are_generated_files() -> None:
    assert {deploy_workflow(t) for t in DEPLOY_TARGETS} <= set(GENERATED_WORKFLOWS)
    # The old name stays listed, so the regenerator deletes it.
    assert "deploy-hpc.yml" in GENERATED_WORKFLOWS


def test_check_run_of_a_tag_wants_its_commit_on_any_branch() -> None:
    run = {
        "path": ".github/workflows/ci.yml",
        "repository": {"full_name": "org/a"},
        "head_branch": "master",
        "head_sha": "b" * 40,
        "event": "push",
        "conclusion": "success",
    }
    assert deploy.check_run(run, repo="org/a", sha="b" * 40) == []
    assert "the commit of the tag" in " ".join(deploy.check_run(run, repo="org/a", sha="c" * 40))


def test_select_run_on_a_tag_takes_the_green_run_of_its_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    sha = "b" * 40
    run = {
        "id": 7,
        "path": ".github/workflows/ci.yml",
        "repository": {"full_name": "org/a"},
        "head_branch": "master",
        "head_sha": sha,
        "event": "push",
        "conclusion": "success",
    }
    calls: list[str] = []

    def api(path: str, token: str | None) -> Any:
        calls.append(path)
        return {"workflow_runs": [{**run, "event": "pull_request", "id": 6}, run]} if "/runs?" in path else run

    monkeypatch.setattr(deploy, "select_token", lambda: None)
    monkeypatch.setattr(deploy, "resolve_ref_to_sha", lambda repo, ref, token: sha if ref == "refs/tags/1.2.3" else "")
    monkeypatch.setattr(deploy, "gh_api_rest", api)
    outputs: dict[str, str] = {}
    monkeypatch.setattr(deploy, "write_outputs", outputs.update)
    result = CliRunner().invoke(deploy.main, ["select-run", "--repo", "org/a", "--ref", "1.2.3", "--ref-type", "tag"])
    assert result.exit_code == 0, result.output
    assert f"head_sha={sha}" in calls[0]
    assert outputs == {"run-id": "7", "head-sha": sha}
