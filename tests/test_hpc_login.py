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

RUN_DIR = "$SCRATCH/github-ci/runs/repo-7-2-build-0"
RESOLVED_RUN_DIR = RUN_DIR.replace("$SCRATCH", "/scratch")


@pytest.fixture(autouse=True)
def _a_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "ecmwf/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("GITHUB_JOB", "build")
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
        modules="gcc/12.2 hpcx-openmpi/2.14",
        env={"A": "$HOME/x"},
        working_directory="$SCRATCH/s",
        args=["$HPCPERM/p", "a b"],
    )
    assert lines == [
        "module load gcc/12.2 hpcx-openmpi/2.14 || exit 1",
        "set -euo pipefail",
        "export A='$HOME/x'",
        'cd -- "$SCRATCH/s"',
        """set -- "$HPCPERM/p" 'a b'""",
    ]
    assert login.prologue() == ["set -euo pipefail"]


@pytest.mark.parametrize(
    "kwargs", [{"modules": "gcc;id"}, {"working_directory": "/x$(id)"}], ids=["module", "working-directory"]
)
def test_prologue_rejects_what_could_run_commands(kwargs: dict[str, Any]) -> None:
    with pytest.raises(CIError):
        login.prologue(**kwargs)


def test_each_job_has_its_own_default_directory() -> None:
    job = {"GITHUB_REPOSITORY": "ecmwf/repo", "GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": "2", "GITHUB_JOB": "build"}
    assert login.default_run_dir("$SCRATCH/github-ci/", job) == RUN_DIR
    assert login.default_run_dir("$SCRATCH/github-ci", {**job, "HPC_JOB_INDEX": "3"}).endswith("-build-3")
    assert login.prologue(working_directory=RUN_DIR, create=True)[-2:] == [
        f'mkdir -p -- "{RUN_DIR}"',
        f'cd -- "{RUN_DIR}"',
    ]
    with pytest.raises(CIError, match="GITHUB_JOB"):
        login.default_run_dir("$SCRATCH/github-ci", {k: v for k, v in job.items() if k != "GITHUB_JOB"})
    with pytest.raises(CIError, match="HPC_CI_REMOTE_WORK_DIR"):
        login.default_run_dir("", job)


@pytest.mark.parametrize(("run", "script_text"), [("", ""), ("echo", "echo")])
def test_exactly_one_of_run_and_script(run: str, script_text: str) -> None:
    with pytest.raises(CIError, match="exactly one"):
        login.body_of(run=run, script_text=script_text)


def test_values_arrive_as_given_program_on_stdin(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    conn = RecordingShell()
    hostile = """s3$cret"`touch pwned`$(touch pwned)'\\"""
    program = login.login_program(
        body='printf "%s|" "$#" "$1" "$2" "$TOKEN" "$(pwd)"; read -r x || echo "no stdin"; echo oops >&2; exit 3',
        env={"TOKEN": hostile},
        working_directory=str(tmp_path),
        args=[hostile, "${HOME}"],
    )
    assert login.execute(conn, program) == 3
    out = capfd.readouterr().out
    assert f"2|{hostile}|{Path.home()}|{hostile}|{tmp_path}|" in out
    assert "no stdin" in out
    assert "oops" in out
    assert not (tmp_path / "pwned").exists()
    assert not any("s3$cret" in arg for argv in conn.argvs for arg in argv)


def test_exec_login_dryrun_masks_env_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HPC_ENV", "TOKEN=s3cret")
    result = CliRunner().invoke(orch.main, ["exec-login", "--site", "ac-batch", "--run", "echo hi", "--dryrun"])
    assert result.exit_code == 0, result.output
    assert "export TOKEN='***'" in result.output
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
    [("", 0, True), (RESOLVED_RUN_DIR, 0, True), ("", 3, False)],
    ids=["default", "default-resolved", "failure-keeps-it"],
)
def test_exec_login_exits_with_the_remote_status_and_cleans_up_after_a_success(
    monkeypatch: pytest.MonkeyPatch, working_directory: str, returncode: int, removed: bool
) -> None:
    calls = _login_site(monkeypatch, returncode)
    argv = ["exec-login", "--site", "ac-batch", "--run", "make", "--cleanup"]
    if working_directory:
        argv += ["--working-directory", working_directory]
    result = CliRunner().invoke(orch.main, argv)
    assert result.exit_code == returncode, result.output
    assert calls[1:] == ([("remove", RESOLVED_RUN_DIR)] if removed else [])


def test_cleanup_fails_for_any_other_directory_before_running(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _login_site(monkeypatch, 0)
    result = CliRunner().invoke(
        orch.main,
        ["exec-login", "--site", "ac-batch", "--run", "make", "--working-directory", "$HPCPERM/x", "--cleanup"],
    )
    assert result.exit_code != 0
    assert "only the job's default directory" in result.output
    assert calls == []


def _job(body: str, **kwargs: Any) -> str:
    defaults: dict[str, Any] = {"args": [], "sbatch": "", "output": "/s/hpc-jobs/j.out", "job_name": "j"}
    return login.job_script(body=body, **{**defaults, **kwargs})


def test_job_script_lifts_the_scripts_sbatch_header() -> None:
    script = _job("#!/bin/bash\n#SBATCH --qos=nf\n# a comment\necho body\n", sbatch="--time=10", args=["a"])
    lines = script.splitlines()
    assert lines[:6] == [
        "#!/bin/bash -l",
        "#SBATCH --time=10",
        "#SBATCH --qos=nf",
        "#SBATCH --output=/s/hpc-jobs/j.out",
        "#SBATCH --error=/s/hpc-jobs/j.out",
        "#SBATCH --job-name=j",
    ]
    assert lines[-2:] == ['set -- "a"', "echo body"]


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


@pytest.mark.parametrize("verdict", ["SUCCESS", "FAILURE", "TIMEOUT"])
def test_submit_run_cleans_up_after_a_success_and_cancels_after_a_timeout(
    monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    calls: list[Any] = []

    class Conn:
        def execute(self, argv: Sequence[str], **_: Any) -> FakeProc:
            if argv[0] == "rm":
                calls.append(tuple(argv))
            return FakeProc()

    submitted: dict[str, Any] = {}

    def submit(**kw: Any) -> tuple[int, str]:
        submitted.update(kw, script=Path(kw["script_path"]).read_text())
        return 42, "submitted"

    monkeypatch.setattr(transfer, "remove_tree", lambda _conn, remote_dir: calls.append(("tree", remote_dir)))

    def cancel_job(**kw: Any) -> tuple[int, str]:
        calls.append(("cancel", kw["jid"]))
        return kw["jid"], "OK"

    monkeypatch.setattr(orch, "cancel_job", cancel_job)
    monkeypatch.setattr(orch, "load_site", lambda *_a, **_k: _Site(Conn()))
    monkeypatch.setattr(orch, "ensure_batch_site", lambda *_a: None)
    monkeypatch.setattr(orch, "resolve_remote_path", lambda _conn, path: path.replace("$SCRATCH", "/scratch"))
    monkeypatch.setattr(orch, "submit_or_reattach", submit)
    monkeypatch.setattr(orch, "_install_cancel_handler", lambda *_a: None)
    monkeypatch.setattr(orch, "_stream_job_output", lambda *_a: None)
    monkeypatch.setattr(orch, "_stop_stream", lambda _p: None)
    monkeypatch.setattr(orch, "_echo_remote_output", lambda *_a: None)
    monkeypatch.setattr(orch, "wait_for_job", lambda **_k: verdict)
    result = CliRunner().invoke(
        orch.main,
        ["submit-run", "--site", "ac-batch", "--run", "./build.sh tests", "--job-name", "gh-x-1-1-abc", "--cleanup"],
    )
    out = "/scratch/github-ci/hpc-jobs/gh-x-1-1-abc"
    assert submitted["output"] == f"{out}.out"
    assert "./build.sh tests" in submitted["script"]
    assert f'mkdir -p -- "{RUN_DIR}"' in submitted["script"]
    if verdict == "SUCCESS":
        assert result.exit_code == 0, result.output
        assert calls == [("rm", "-f", f"{out}.out", f"{out}.sh"), ("tree", RESOLVED_RUN_DIR)]
    else:
        assert result.exit_code != 0
        assert "did not succeed" in result.output
        assert calls == ([("cancel", 42)] if verdict == "TIMEOUT" else [])


def test_submit_run_needs_a_work_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HPC_CI_REMOTE_WORK_DIR")
    result = CliRunner().invoke(orch.main, ["submit-run", "--site", "ac-batch", "--run", "make", "--job-name", "j"])
    assert result.exit_code != 0
    assert "HPC_CI_REMOTE_WORK_DIR" in result.output


def test_cancel_run_stops_the_submitter_then_cancels_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    class Conn:
        def execute(self, argv: Sequence[str], **_: Any) -> FakeProc:
            calls.append(tuple(argv))
            return FakeProc()

    monkeypatch.setattr(orch, "stop_local_submitters", lambda name, command: calls.append(("stop", name, command)))
    monkeypatch.setattr(orch, "load_site", lambda *_a, **_k: _Site(Conn()))
    monkeypatch.setattr(orch, "resolve_remote_path", lambda _conn, path: path.replace("$SCRATCH", "/scratch"))
    monkeypatch.setattr(orch, "find_active_job_by_name", lambda _conn, job_name, user: 42)

    def cancel_job(**kw: Any) -> tuple[int, None]:
        calls.append(("cancel", kw["jid"]))
        return 0, None

    monkeypatch.setattr(orch, "cancel_job", cancel_job)
    result = CliRunner().invoke(orch.main, ["cancel-run", "--site", "ac-batch", "--job-name", "gh-x-1-1-abc"])
    assert result.exit_code == 0, result.output
    assert calls == [
        ("stop", "gh-x-1-1-abc", "submit-run"),
        ("rm", "-f", "/scratch/github-ci/hpc-jobs/gh-x-1-1-abc.secrets"),
        ("cancel", 42),
    ]


def _write_secrets(path: Path, secrets: dict[str, str]) -> None:
    subprocess.run(["bash"], input=login.secrets_program(str(path), secrets), text=True, check=True)


@pytest.mark.parametrize(("body", "sentinel"), [('echo "got $TOKEN"', "SUCCESS"), ("exit 3", "FAILURE")])
def test_job_script_sources_the_secrets_file_and_removes_it_at_the_end(
    tmp_path: Path, body: str, sentinel: str
) -> None:
    secrets = tmp_path / "j.secrets"
    token = "a'b\"c $HOME `x`"
    _write_secrets(secrets, {"TOKEN": token})
    assert secrets.stat().st_mode & 0o077 == 0
    script = _job(body, secrets_file=str(secrets))
    assert token not in script
    path = tmp_path / "job.sh"
    path.write_text(script)
    proc = subprocess.run(["bash", str(path)], capture_output=True, text=True, env={"SLURM_JOB_ID": "42"})
    lines = proc.stdout.splitlines()
    assert lines[-1] == f"Finished: {sentinel} 42"
    if sentinel == "SUCCESS":
        assert f"got {token}" in lines
    assert not secrets.exists()


def test_job_script_fails_without_its_secrets_file(tmp_path: Path) -> None:
    path = tmp_path / "job.sh"
    path.write_text(_job("echo never", secrets_file=str(tmp_path / "gone.secrets")))
    proc = subprocess.run(["bash", str(path)], capture_output=True, text=True, env={"SLURM_JOB_ID": "42"})
    assert proc.stdout.splitlines()[-1] == "Finished: FAILURE 42"
    assert "secrets file" in proc.stderr + proc.stdout


@pytest.mark.parametrize("verdict", ["SUCCESS", "FAILURE"])
def test_submit_run_ships_secrets_beside_the_job_script_and_removes_them(
    monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    calls: list[Any] = []
    programs: list[str] = []

    class Conn:
        def execute(self, argv: Sequence[str], **_: Any) -> FakeProc:
            calls.append(tuple(argv))
            return FakeProc()

    submitted: dict[str, Any] = {}

    def submit(**kw: Any) -> tuple[int, str]:
        submitted.update(kw, script=Path(kw["script_path"]).read_text())
        return 42, "submitted"

    def execute(_conn: Any, program: str, *, name: str) -> int:
        programs.append(program)
        return 0

    monkeypatch.setattr(login, "execute", execute)
    monkeypatch.setattr(orch, "load_site", lambda *_a, **_k: _Site(Conn()))
    monkeypatch.setattr(orch, "ensure_batch_site", lambda *_a: None)
    monkeypatch.setattr(orch, "resolve_remote_path", lambda _conn, path: path.replace("$SCRATCH", "/scratch"))
    monkeypatch.setattr(orch, "submit_or_reattach", submit)
    monkeypatch.setattr(orch, "_install_cancel_handler", lambda *_a: None)
    monkeypatch.setattr(orch, "_stream_job_output", lambda *_a: None)
    monkeypatch.setattr(orch, "_stop_stream", lambda _p: None)
    monkeypatch.setattr(orch, "_echo_remote_output", lambda *_a: None)
    monkeypatch.setattr(orch, "wait_for_job", lambda **_k: verdict)
    monkeypatch.setenv("HPC_SECRETS", "TOKEN=s3cr3t")
    result = CliRunner().invoke(
        orch.main, ["submit-run", "--site", "ac-batch", "--run", "./test.sh", "--job-name", "gh-x-1-1-abc"]
    )
    secrets = "/scratch/github-ci/hpc-jobs/gh-x-1-1-abc.secrets"
    assert (result.exit_code == 0) == (verdict == "SUCCESS"), result.output
    assert "s3cr3t" not in submitted["script"] + result.output
    assert f". {secrets}" in submitted["script"]
    assert programs == [login.secrets_program(secrets, {"TOKEN": "s3cr3t"})]
    assert calls[-1] == ("rm", "-f", secrets)
