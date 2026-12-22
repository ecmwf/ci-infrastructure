# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Programs for ``execute-on-hpc-login`` and ``submit-to-hpc``: a prologue (modules, env, cd) and a body.

On a login node the program travels over ssh's stdin, never on a command line or a disk, so
``env`` may carry secrets. In a job it is written into the job script, so it may not.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from collections.abc import Mapping, Sequence
from typing import Any, Final

from .._errors import CIError
from . import jobscript

_MODULE: Final = re.compile(r"^[A-Za-z0-9_.+/@:=-]+$")
_ENV_NAME: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: Safe in double quotes: variables expand, but without ( ` ; or quotes no command can run.
_EXPANDABLE: Final = re.compile(r"^[A-Za-z0-9_/.${}=:+@,-]+$")
_JOB_NAME: Final = re.compile(r"^[A-Za-z0-9._-]+$")
_RESERVED_SBATCH: Final = re.compile(r"^#SBATCH\s+(-o|--output|-e|--error|-J|--job-name)(\s|=|$)")

#: The subdirectory of the work dir holding each job's default directory; the nightly GC sweeps it.
RUNS_SUBDIR: Final = "runs"

#: Reads the program from stdin before running it: commands in it that read stdin get EOF, not the program's rest.
#: stderr joins stdout, as the ssh wrapper holds stderr back until ssh exits.
LOGIN_ENTRY: Final = 'exec 2>&1; _ci_program=$(cat); exec </dev/null; eval "$_ci_program"'


def parse_env(lines: str) -> dict[str, str]:
    """``KEY=VALUE`` lines; values are taken as given."""
    env: dict[str, str] = {}
    for line in lines.splitlines():
        if not line.strip():
            continue
        name, sep, value = line.lstrip().partition("=")
        if not sep or not _ENV_NAME.fullmatch(name):
            raise CIError(f"env line {line!r} is not KEY=VALUE with KEY a shell variable name")
        env[name] = value
    return env


def expandable(what: str, value: str) -> str:
    if not _EXPANDABLE.fullmatch(value):
        raise CIError(f"{what} {value!r} may hold only letters, digits, and _ / . - = : + @ , $ {{ }}")
    return value


def default_run_dir(remote_work_dir: str, environ: Mapping[str, str]) -> str:
    """``<work dir>/runs/<repo>-<run id>-<attempt>-<job>-<matrix index>``: one per job, as checkout-to-hpc names it."""
    if not remote_work_dir:
        raise CIError(
            "no default working directory without a work dir: set HPC_CI_REMOTE_WORK_DIR from "
            "vars.HPC_CI_REMOTE_WORK_DIR in the workflow's env"
        )
    try:
        repo = environ["GITHUB_REPOSITORY"].rpartition("/")[2]
        run, attempt, job = environ["GITHUB_RUN_ID"], environ["GITHUB_RUN_ATTEMPT"], environ["GITHUB_JOB"]
    except KeyError as missing:
        raise CIError(f"no default working directory without {missing}; give one") from None
    index = environ.get("HPC_JOB_INDEX") or "0"
    work_dir = expandable("HPC_CI_REMOTE_WORK_DIR", remote_work_dir.rstrip("/"))
    return f"{work_dir}/{RUNS_SUBDIR}/{repo}-{run}-{attempt}-{job}-{index}"


def prologue(
    *,
    modules: str = "",
    env: Mapping[str, str] | None = None,
    working_directory: str = "",
    create: bool = False,
    args: Sequence[str] = (),
) -> list[str]:
    """``module load`` comes before ``set -u``: module functions read unset variables.
    ``env`` values arrive as given; ``working_directory`` and args made of safe characters may name variables."""
    names = modules.split()
    for name in names:
        if not _MODULE.fullmatch(name):
            raise CIError(f"modules: {name!r} is not a module name")
    out = [f"module load {' '.join(names)} || exit 1"] if names else []
    out.append("set -euo pipefail")
    out.extend(f"export {name}={shlex.quote(value)}" for name, value in (env or {}).items())
    if working_directory:
        quoted = f'"{expandable("working-directory", working_directory)}"'
        if create:
            out.append(f"mkdir -p -- {quoted}")
        out.append(f"cd -- {quoted}")
    if args:
        out.append("set --" + "".join(f' "{a}"' if _EXPANDABLE.fullmatch(a) else f" {shlex.quote(a)}" for a in args))
    return out


def body_of(*, run: str, script_text: str) -> str:
    if bool(run) == bool(script_text):
        raise CIError("give exactly one of run and script")
    return run or script_text


def login_program(
    *,
    body: str,
    modules: str = "",
    env: Mapping[str, str] | None = None,
    working_directory: str = "",
    create: bool = False,
    args: Sequence[str] = (),
) -> str:
    lines = prologue(modules=modules, env=env, working_directory=working_directory, create=create, args=args)
    return "\n".join([*lines, body]) + "\n"


def execute(conn: Any, program: str, *, name: str = "execute-on-hpc-login") -> int:
    """The remote exit status; output streams to this process's stdout. The command line is always the same."""
    sys.stdout.flush()
    proc = conn.execute(["bash", "-lc", LOGIN_ENTRY, name], stdin=subprocess.PIPE, stdout=sys.stdout)
    proc.communicate(program.encode())
    sys.stdout.flush()
    return int(proc.returncode)


def sbatch_lines(text: str) -> list[str]:
    """``#SBATCH`` lines; a bare option such as ``--qos=nf`` gets the prefix."""
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("-"):
            line = f"#SBATCH {line}"
        if not line.startswith("#SBATCH"):
            raise CIError(f"sbatch: {raw!r} is neither an #SBATCH line nor an option")
        out.append(line)
    return out


def check_job_name(name: str) -> str:
    if not _JOB_NAME.fullmatch(name):
        raise CIError(f"job-name {name!r} may hold only letters, digits and . _ -")
    return name


def job_script(
    *,
    body: str,
    args: Sequence[str],
    sbatch: str,
    output: str,
    job_name: str,
    modules: str = "",
    env: Mapping[str, str] | None = None,
    working_directory: str = "",
    create: bool = False,
    secrets_file: str = "",
) -> str:
    """The sentinel comes from an EXIT trap, so ``exit``, ``set -e`` and a clean end all report.

    ``secrets_file`` is sourced before the program and removed when the job ends, so a requeued job still finds it."""
    _shebang, header, rest = jobscript._split_header(body)
    directives = [*sbatch_lines(sbatch), *(h.strip() for h in header if h.strip().startswith("#SBATCH"))]
    for line in directives:
        if _RESERVED_SBATCH.match(line):
            raise CIError(f"sbatch: {line!r} is set by the action; use its job-name input")
    out = [
        "#!/bin/bash -l",
        *directives,
        f"#SBATCH --output={output}",
        f"#SBATCH --error={output}",
        f"#SBATCH --job-name={check_job_name(job_name)}",
        "",
        "_ci_on_exit() {",
        "  local status=$?",
        *([f"  rm -f -- {shlex.quote(secrets_file)}"] if secrets_file else []),
        "  if [ $status -eq 0 ]; then",
        f"    {jobscript.sentinel_echo(jobscript.SENTINEL_SUCCESS)}",
        "  else",
        f"    {jobscript.sentinel_echo(jobscript.SENTINEL_FAILURE)}",
        "  fi",
        "}",
        "trap _ci_on_exit EXIT",
        *prologue(modules=modules, env=env, working_directory=working_directory, create=create, args=args),
        *(_source_secrets(secrets_file) if secrets_file else []),
        *rest,
    ]
    return "\n".join(out) + "\n"


def _source_secrets(path: str) -> list[str]:
    quoted = shlex.quote(path)
    return [
        f"[ -r {quoted} ] || {{ echo 'ci: secrets file {path} is missing' >&2; exit 1; }}",
        f". {quoted}",
    ]


def secrets_program(path: str, secrets: Mapping[str, str]) -> str:
    """Writes ``secrets`` as ``export`` lines to ``path``, readable by the user only; it travels over ssh's stdin."""
    content = "".join(f"export {name}={shlex.quote(value)}\n" for name, value in secrets.items())
    return f"set -euo pipefail\numask 077\nprintf '%s' {shlex.quote(content)} > {shlex.quote(path)}\n"
