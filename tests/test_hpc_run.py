# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""`run` (actions/run-on-hpc): a templated job, no source, no artifact."""

from __future__ import annotations

import contextlib
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ci_infrastructure.hpc import jobscript, transfer
from ci_infrastructure.hpc import orchestrate as orch


def _job(template: str, data: dict[str, Any] | None = None, **kw: Any) -> str:
    recipe = jobscript.render_generic_job(template=template, template_data=data or {}, **kw)
    return jobscript.render_job_script(
        repo_script=recipe, output_path="/scratch/ci/hpc-jobs/run.out", job_name="ci-run"
    )


def _bash(script: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    path = tmp_path / "job.sh"
    path.write_text(script)
    env = {"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path)}
    return subprocess.run(["bash", str(path)], env=env, capture_output=True, text=True, cwd="/")


def test_the_template_renders_with_the_data_below_the_directives() -> None:
    script = _job(
        "echo {{ who }}",
        {"who": "anemoi"},
        sbatch_options="#SBATCH --qos=nf\n  #SBATCH --mem=8G\n",
    )
    lines = script.splitlines()
    assert lines[:3] == ["#!/bin/bash", "#SBATCH --qos=nf", "#SBATCH --mem=8G"]
    assert "#SBATCH --job-name=ci-run" in lines
    assert lines.index("#SBATCH --output=/scratch/ci/hpc-jobs/run.out") < lines.index("echo anemoi")
    assert 'cd "${TMPDIR:-/tmp}"' in lines


def test_a_job_dir_replaces_tmpdir() -> None:
    assert 'cd "$PERM/venvs"' in _job("true", job_dir="$PERM/venvs").splitlines()


def test_a_generic_job_exports_no_build_variables() -> None:
    script = _job("true")
    assert "CMAKE_PREFIX_PATH" not in script
    assert "CI_INSTALL_PREFIX" not in script


def test_values_are_inserted_as_they_are() -> None:
    assert 'echo "a & <b>"' in _job('echo "{{ v }}"', {"v": "a & <b>"})


def test_a_name_missing_from_the_data_fails() -> None:
    with pytest.raises(jobscript.JobTemplateError, match="undefined"):
        _job("echo {{ missing }}", {"other": 1})


def test_a_command_among_the_directives_fails() -> None:
    with pytest.raises(jobscript.JobTemplateError, match="sbatch-options"):
        _job("true", sbatch_options="#SBATCH --qos=nf\nmodule load x\n")


def test_an_empty_template_fails() -> None:
    with pytest.raises(jobscript.JobTemplateError, match="renders nothing"):
        _job("{% if false %}x{% endif %}\n")


def test_the_job_succeeds_in_tmpdir_with_ci_hpc_generics_shell_options(tmp_path: Path) -> None:
    # Unset variables and a failing pipe head pass, as under ci-hpc-generic's `set -ex`.
    proc = _bash(_job('pwd\necho "${UNSET_VAR}"\nfalse | true\necho body-done'), tmp_path)
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.splitlines()
    assert str(tmp_path) in out
    assert out[-2] == "body-done"
    assert out[-1].startswith(jobscript.SENTINEL_SUCCESS)


def test_a_failing_command_writes_the_failure_sentinel(tmp_path: Path) -> None:
    proc = _bash(_job("false\necho never"), tmp_path)
    assert proc.returncode != 0
    assert "never" not in proc.stdout
    assert proc.stdout.splitlines()[-1].startswith(jobscript.SENTINEL_FAILURE)


class _Site:
    _connection = None


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """`run` against a fake cluster; `verdict` sets the job's outcome, `submitted` records the script."""
    state: dict[str, Any] = {"verdict": "SUCCESS", "submitted": []}

    @contextlib.contextmanager
    def remote_lock(*_a: object, **_k: object) -> Iterator[None]:
        yield

    def submit_or_reattach(**kw: Any) -> tuple[int, str]:
        state["submitted"].append((kw["job_name"], kw["output"], Path(kw["script_path"]).read_text()))
        return 42, "submitted"

    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setattr(orch, "load_site", lambda *_a, **_k: _Site())
    monkeypatch.setattr(orch, "ensure_batch_site", lambda *_a: None)
    monkeypatch.setattr(orch, "resolve_remote_path", lambda _conn, path: path.replace("$SCRATCH", "/scratch"))
    monkeypatch.setattr(transfer, "remote_lock", remote_lock)
    monkeypatch.setattr(orch, "submit_or_reattach", submit_or_reattach)
    monkeypatch.setattr(orch, "follow_job", lambda *_a, **_k: state["verdict"])
    monkeypatch.setattr(orch, "last_stage", lambda *_a: None)
    return state


def _run(*extra: str, env: dict[str, str] | None = None) -> Any:
    args = ["run", "--site", "hpc-batch", "--name", "run-7-1-abc", "--remote-work-dir", "$SCRATCH/ci", *extra]
    return CliRunner().invoke(orch.main, args, env={"CI_HPC_TEMPLATE": "echo {{ x }}", **(env or {})})


def test_run_submits_the_rendered_job_and_succeeds(cluster: dict[str, Any]) -> None:
    result = _run(env={"CI_HPC_TEMPLATE_DATA": "x: 1", "CI_HPC_SBATCH_OPTIONS": "#SBATCH --qos=nf"})
    assert result.exit_code == 0, result.output
    [(job_name, output, script)] = cluster["submitted"]
    assert job_name == "ci-run-7-1-abc"
    assert output == "/scratch/ci/hpc-jobs/run-7-1-abc.out"
    assert "#SBATCH --qos=nf" in script
    assert "echo 1" in script.splitlines()


@pytest.mark.parametrize("verdict", ["FAILURE", "VANISHED", "TIMEOUT"])
def test_run_fails_when_the_job_does(cluster: dict[str, Any], verdict: str) -> None:
    cluster["verdict"] = verdict
    result = _run(env={"CI_HPC_TEMPLATE_DATA": "x: 1"})
    assert result.exit_code != 0
    assert "HPC job 42 for 'run-7-1-abc' did not succeed" in result.output


@pytest.mark.parametrize(
    ("extra", "env", "message"),
    [
        ((), {"CI_HPC_TEMPLATE_DATA": "[1, 2]"}, "YAML mapping"),
        ((), {}, "undefined"),
        (("--name", "../x"), {"CI_HPC_TEMPLATE_DATA": "x: 1"}, "safe path segment"),
    ],
    ids=["data-not-a-mapping", "name-not-in-data", "unsafe-name"],
)
def test_run_refuses_before_submitting(
    cluster: dict[str, Any], extra: tuple[str, ...], env: dict[str, str], message: str
) -> None:
    result = _run(*extra, env=env)
    assert result.exit_code != 0
    assert message in result.output
    assert cluster["submitted"] == []


def test_cancel_stops_a_run_submitter_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "101").mkdir()
    (tmp_path / "101" / "cmdline").write_bytes(b"python\0-m\0ci_infrastructure.hpc\0run\0--name\0run-7-1-abc\0")
    killed: list[int] = []

    def kill(pid: int, _sig: int) -> None:
        killed.append(pid)
        (tmp_path / "101" / "cmdline").unlink()
        (tmp_path / "101").rmdir()

    monkeypatch.setattr(os, "kill", kill)
    orch.stop_local_submitters("run-7-1-abc", proc_root=tmp_path, timeout=1)
    assert killed == [101]
