# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""execute-on-hpc-login and submit-to-hpc: the program, its transport and the job around it."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from conftest import FakeProc

from ci_infrastructure._errors import CIError
from ci_infrastructure.hpc import login, transfer
from ci_infrastructure.hpc import orchestrate as orch

RUN_DIR = "$SCRATCH/github-ci/runs/repo-7-2"


@pytest.fixture(autouse=True)
def _a_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "ecmwf/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("HPC_CI_REMOTE_WORK_DIR", "$SCRATCH/github-ci")


class RecordingShell:
    """A connection running the remote command here, recording each argv."""

    def __init__(self) -> None:
        self.argvs: list[list[str]] = []

    def execute(self, argv: Sequence[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        self.argvs.append([str(a) for a in argv])
        return subprocess.Popen(argv, **kwargs)


def test_prologue_loads_modules_before_set_u_then_exports_and_cds() -> None:
    lines = login.prologue(
        modules="gcc/12.2 hpcx-openmpi/2.14", env={"A": "$HOME/x"}, working_directory="$SCRATCH/s", args=["a b", "$P"]
    )
    assert lines == [
        "module load gcc/12.2 hpcx-openmpi/2.14 || exit 1",
        "set -euo pipefail",
        'export A="$HOME/x"',
        'cd -- "$SCRATCH/s"',
        'set -- "a b" "$P"',
    ]
    assert login.prologue() == ["set -euo pipefail"]


def test_the_default_working_directory_is_the_runs_and_is_created() -> None:
    run = {"GITHUB_REPOSITORY": "ecmwf/repo", "GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": "2"}
    assert login.default_run_dir("$SCRATCH/github-ci/", run) == RUN_DIR
    assert login.prologue(working_directory=RUN_DIR, create=True)[-2:] == [
        f'mkdir -p -- "{RUN_DIR}"',
        f'cd -- "{RUN_DIR}"',
    ]
    with pytest.raises(CIError, match="GITHUB_RUN_ID"):
        login.default_run_dir("$SCRATCH/github-ci", {"GITHUB_REPOSITORY": "ecmwf/repo"})
    with pytest.raises(CIError, match="HPC_CI_REMOTE_WORK_DIR"):
        login.default_run_dir("", run)


def test_the_nightly_gc_sweeps_the_run_directories() -> None:
    assert login.RUNS_SUBDIR in orch.GC_SUBDIRS


@pytest.mark.parametrize(
    "kwargs",
    [{"modules": "gcc;id"}, {"env": {"A": 'x"y'}}, {"working_directory": "/x`id`"}, {"args": ["a\\b"]}],
    ids=["module", "env", "working-directory", "args"],
)
def test_prologue_rejects_what_could_run_commands(kwargs: dict[str, Any]) -> None:
    with pytest.raises(CIError):
        login.prologue(**kwargs)


@pytest.mark.parametrize(("run", "script_text"), [("", ""), ("echo", "echo")])
def test_exactly_one_of_run_and_script(run: str, script_text: str) -> None:
    with pytest.raises(CIError, match="exactly one"):
        login.body_of(run=run, script_text=script_text)


def test_execute_sends_the_program_on_stdin_only(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    conn = RecordingShell()
    program = login.login_program(
        body='echo "$# [$1] $TOKEN $(pwd)"; read -r x || echo "no stdin"; echo oops >&2; exit 3',
        env={"TOKEN": "s3cret"},
        working_directory=str(tmp_path),
        args=["a b", "c"],
    )
    assert login.execute(conn, program) == 3
    out = capfd.readouterr().out
    assert f"2 [a b] s3cret {tmp_path}" in out
    assert "no stdin" in out
    assert "oops" in out
    assert not any("s3cret" in arg for argv in conn.argvs for arg in argv)


def test_exec_login_dryrun_masks_env_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HPC_ENV", "TOKEN=s3cret")
    result = CliRunner().invoke(orch.main, ["exec-login", "--site", "ac-batch", "--run", "echo hi", "--dryrun"])
    assert result.exit_code == 0, result.output
    assert 'export TOKEN="***"' in result.output
    assert "s3cret" not in result.output
    assert f'cd -- "{RUN_DIR}"' in result.output


def _login_site(monkeypatch: pytest.MonkeyPatch, returncode: int) -> list[Any]:
    """Records ("run", program) and ("remove", dir); $SCRATCH resolves to /scratch."""
    calls: list[Any] = []
    monkeypatch.setattr(orch, "load_site", lambda *_a, **_k: _Site(None))
    monkeypatch.setattr(orch, "resolve_remote_path", lambda _conn, path: path.replace("$SCRATCH", "/scratch"))

    def execute(_conn: Any, program: str) -> int:
        calls.append(("run", program))
        return returncode

    monkeypatch.setattr(login, "execute", execute)
    monkeypatch.setattr(transfer, "remove_tree", lambda _conn, remote_dir: calls.append(("remove", remote_dir)))
    return calls


@pytest.mark.parametrize(
    ("working_directory", "returncode", "removed"),
    [("", 0, True), ("/scratch/github-ci/runs/repo-7-2", 0, True), ("", 3, False)],
    ids=["default", "default-resolved", "failure-keeps-it"],
)
def test_exec_login_cleanup_removes_the_run_directory_after_a_success(
    monkeypatch: pytest.MonkeyPatch, working_directory: str, returncode: int, removed: bool
) -> None:
    calls = _login_site(monkeypatch, returncode)
    argv = ["exec-login", "--site", "ac-batch", "--run", "make", "--cleanup"]
    if working_directory:
        argv += ["--working-directory", working_directory]
    result = CliRunner().invoke(orch.main, argv)
    assert result.exit_code == returncode, result.output
    assert [c[0] for c in calls] == (["run", "remove"] if removed else ["run"])
    if removed:
        assert calls[-1] == ("remove", "/scratch/github-ci/runs/repo-7-2")


def test_cleanup_fails_for_any_other_directory_before_running(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _login_site(monkeypatch, 0)
    result = CliRunner().invoke(
        orch.main,
        ["exec-login", "--site", "ac-batch", "--run", "make", "--working-directory", "$HPCPERM/x", "--cleanup"],
    )
    assert result.exit_code != 0
    assert "only the run's default directory" in result.output
    assert calls == []


def test_exec_login_exits_with_the_remote_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orch, "load_site", lambda *_a, **_k: type("Site", (), {"_connection": None})())
    monkeypatch.setattr(login, "execute", lambda _conn, _program: 7)
    result = CliRunner().invoke(orch.main, ["exec-login", "--site", "ac-batch", "--run", "exit 7"])
    assert result.exit_code == 7


def test_sbatch_lines_prefix_bare_options() -> None:
    assert login.sbatch_lines("--qos=nf\n\n#SBATCH --time=00:10:00\n") == [
        "#SBATCH --qos=nf",
        "#SBATCH --time=00:10:00",
    ]
    with pytest.raises(CIError):
        login.sbatch_lines("qos=nf")


def _job(body: str, **kwargs: Any) -> str:
    defaults: dict[str, Any] = {"args": [], "sbatch": "", "output": "/s/hpc-jobs/j.out", "job_name": "j"}
    return login.job_script(body=body, **{**defaults, **kwargs})


def test_job_script_lifts_the_scripts_sbatch_header() -> None:
    script = _job("#!/bin/bash\n#SBATCH --qos=nf\n# a comment\necho body\n", sbatch="--time=10", args=["a b"])
    lines = script.splitlines()
    assert lines[:6] == [
        "#!/bin/bash -l",
        "#SBATCH --time=10",
        "#SBATCH --qos=nf",
        "#SBATCH --output=/s/hpc-jobs/j.out",
        "#SBATCH --error=/s/hpc-jobs/j.out",
        "#SBATCH --job-name=j",
    ]
    assert lines[-2:] == ['set -- "a b"', "echo body"]


@pytest.mark.parametrize("line", ["--job-name=x", "-J x", "--output=/x", "-e /x"])
def test_job_script_refuses_what_the_action_sets(line: str) -> None:
    with pytest.raises(CIError, match="set by the action"):
        _job("echo", sbatch=line)


@pytest.mark.parametrize(
    ("body", "sentinel"),
    [("echo ok", "SUCCESS"), ("false\necho never", "FAILURE"), ("exit 3", "FAILURE")],
    ids=["clean", "set-e", "exit"],
)
def test_job_script_reports_through_the_sentinel(tmp_path: Path, body: str, sentinel: str) -> None:
    path = tmp_path / "job.sh"
    path.write_text(_job(body))
    proc = subprocess.run(["bash", str(path)], capture_output=True, text=True, env={"SLURM_JOB_ID": "42"})
    assert proc.stdout.splitlines()[-1] == f"Finished: {sentinel} 42"


class _Site:
    def __init__(self, conn: Any) -> None:
        self._connection = conn

    def _get_state(self, jid: int, strict: bool = False) -> str | None:
        return None


@pytest.mark.parametrize("verdict", ["SUCCESS", "FAILURE"])
def test_submit_run_cleans_up_only_after_a_success(monkeypatch: pytest.MonkeyPatch, verdict: str) -> None:
    removed: list[list[str]] = []
    monkeypatch.setattr(transfer, "remove_tree", lambda _conn, remote_dir: removed.append(["tree", remote_dir]))

    class Conn:
        def execute(self, argv: Sequence[str], **_: Any) -> FakeProc:
            if argv[0] == "rm":
                removed.append(list(argv))
            return FakeProc()

    submitted: dict[str, Any] = {}

    def submit(**kw: Any) -> tuple[int, str]:
        submitted.update(kw, script=Path(kw["script_path"]).read_text())
        return 42, "submitted"

    monkeypatch.setattr(orch, "load_site", lambda *_a, **_k: _Site(Conn()))
    monkeypatch.setattr(orch, "ensure_batch_site", lambda *_a: None)
    monkeypatch.setattr(orch, "resolve_remote_path", lambda _conn, path: path.replace("$SCRATCH", "/scratch"))
    monkeypatch.setattr(orch, "submit_or_reattach", submit)
    monkeypatch.setattr(orch, "_install_cancel_handler", lambda *_a: None)
    monkeypatch.setattr(orch, "_stream_job_output", lambda *_a: None)
    monkeypatch.setattr(orch, "_stop_stream", lambda _p: None)
    monkeypatch.setattr(orch, "wait_for_job", lambda **_k: verdict)
    result = CliRunner().invoke(
        orch.main,
        ["submit-run", "--site", "ac-batch", "--run", "./build.sh tests", "--job-name", "gh-x-1-1-abc", "--cleanup"],
    )
    out = "/scratch/github-ci/hpc-jobs/gh-x-1-1-abc"
    assert submitted["job_name"] == "gh-x-1-1-abc"
    assert submitted["output"] == f"{out}.out"
    assert "./build.sh tests" in submitted["script"]
    assert f'mkdir -p -- "{RUN_DIR}"' in submitted["script"]
    if verdict == "SUCCESS":
        assert result.exit_code == 0, result.output
        assert removed == [["rm", "-f", f"{out}.out", f"{out}.sh"], ["tree", "/scratch/github-ci/runs/repo-7-2"]]
    else:
        assert result.exit_code != 0
        assert "did not succeed" in result.output
        assert removed == []


def test_cancel_run_stops_the_submitter_then_cancels_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(orch, "stop_local_submitters", lambda name, command: calls.append(("stop", name, command)))
    monkeypatch.setattr(orch, "load_site", lambda *_a, **_k: _Site(None))
    monkeypatch.setattr(orch, "find_active_job_by_name", lambda _conn, job_name, user: 42)

    def cancel_job(**kw: Any) -> tuple[int, None]:
        calls.append(("cancel", kw["jid"]))
        return 0, None

    monkeypatch.setattr(orch, "cancel_job", cancel_job)
    result = CliRunner().invoke(orch.main, ["cancel-run", "--site", "ac-batch", "--job-name", "gh-x-1-1-abc"])
    assert result.exit_code == 0, result.output
    assert calls == [("stop", "gh-x-1-1-abc", "submit-run"), ("cancel", 42)]


def test_submit_run_cancels_the_job_when_the_wait_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    cancelled: list[int] = []

    def cancel_job(**kw: Any) -> tuple[int, str]:
        cancelled.append(kw["jid"])
        return kw["jid"], "CANCELLED"

    monkeypatch.setattr(
        orch, "load_site", lambda *_a, **_k: _Site(type("Conn", (), {"execute": lambda *_a, **_k: FakeProc()})())
    )
    monkeypatch.setattr(orch, "ensure_batch_site", lambda *_a: None)
    monkeypatch.setattr(orch, "resolve_remote_path", lambda _conn, path: path.replace("$SCRATCH", "/scratch"))
    monkeypatch.setattr(orch, "submit_or_reattach", lambda **_k: (42, "submitted"))
    monkeypatch.setattr(orch, "_install_cancel_handler", lambda *_a: None)
    monkeypatch.setattr(orch, "_stream_job_output", lambda *_a: None)
    monkeypatch.setattr(orch, "_stop_stream", lambda _p: None)
    monkeypatch.setattr(orch, "_echo_remote_output", lambda *_a: None)
    monkeypatch.setattr(orch, "wait_for_job", lambda **_k: "TIMEOUT")
    monkeypatch.setattr(orch, "cancel_job", cancel_job)
    result = CliRunner().invoke(
        orch.main, ["submit-run", "--site", "ac-batch", "--run", "sleep 1d", "--job-name", "gh-x-1-1-abc"]
    )
    assert result.exit_code != 0
    assert "timed out" in result.output
    assert cancelled == [42]


def test_submit_run_needs_a_work_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HPC_CI_REMOTE_WORK_DIR")
    result = CliRunner().invoke(orch.main, ["submit-run", "--site", "ac-batch", "--run", "make", "--job-name", "j"])
    assert result.exit_code != 0
    assert "HPC_CI_REMOTE_WORK_DIR" in result.output
