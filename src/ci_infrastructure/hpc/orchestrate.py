#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Submit / wait / cancel a SLURM build job via troika (as a library); used by ``build-on-hpc``.

``submit-wait`` is idempotent: a cache hit skips, an active job with the same
name is reattached, otherwise a fresh job is submitted. The output sentinel,
not ``squeue``, is the verdict; ``squeue`` is only a slow liveness guard.
"""

from __future__ import annotations

import json
import os
import random
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from types import FrameType
from typing import Any, Final, Literal, NamedTuple

import click

from .. import s3_store
from .._errors import CIError
from .._github_api import EXECUTION_HPC_ATOS, write_outputs
from . import jobscript, login, transfer
from .site import SlurmSiteLike, ensure_batch_site, load_site, resolve_remote_path

ACTIVE_STATES: Final = frozenset(
    {"PENDING", "CONFIGURING", "RUNNING", "COMPLETING", "RESIZING", "SUSPENDED", "REQUEUED"}
)

_DEFAULT_GUARD_INTERVAL: Final = 120
_STATUS_INTERVAL: Final = 30  # the step log shows the queue state this often
_DEFAULT_WAIT_TIMEOUT: Final = 6 * 60 * 60
_GRACE_SECONDS: Final = 20  # last look for a late-flushed sentinel after the job leaves the queue
_WAITER_GRACE_SECONDS: Final = 15  # slack over the remote timeout before we give up on the tail itself

Verdict = Literal["SUCCESS", "FAILURE", "VANISHED", "TIMEOUT"]


def _parse_matrix_leg(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        leg = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CIError(f"--matrix-leg is not valid JSON: {exc}") from exc
    if not isinstance(leg, dict):
        raise CIError(f"--matrix-leg must be a JSON object (the matrix leg), got {type(leg).__name__}")
    return leg


def batch_packages(matrix_leg: str) -> dict[str, str]:
    """Package -> artifact name for a kind that publishes several; empty for one."""
    packages = (_parse_matrix_leg(matrix_leg).get("_resolved") or {}).get("packages") or {}
    if len(packages) < 2:
        return {}
    return {name: str(info["own-artifact-name"]) for name, info in packages.items()}


def sccache_wanted(matrix_leg: str) -> bool:
    """A leg opts out with `sccache = false`, e.g. for NVHPC, to which sccache passes -fdiagnostics-color."""
    return _parse_matrix_leg(matrix_leg).get("sccache", True) is not False


def resolve_recipe(repo_script: Path, *, matrix_leg: str, artifact_name: str) -> str:
    source = repo_script.read_text()
    if not jobscript.is_job_template(repo_script):
        return source
    leg = _parse_matrix_leg(matrix_leg)
    if not leg:
        raise CIError(
            f"--job-script {repo_script} is a '{jobscript.JOB_TEMPLATE_SUFFIX}' template, but no "
            "--matrix-leg was passed, so there is nothing to render it against. The build-on-hpc "
            "action forwards it as `matrix-leg: ${{ toJSON(matrix) }}`; a hand-written caller must too."
        )
    try:
        return jobscript.render_job_template(
            template_source=source,
            template_name=str(repo_script),
            leg=leg,
            execution=EXECUTION_HPC_ATOS,
            artifact_name=artifact_name,
            search_path=repo_script.parent,
        )
    except jobscript.JobTemplateError as exc:
        raise CIError(str(exc)) from exc


def write_job_script(path: Path, rendered: str) -> None:
    """Executable, so a leftover can be run by hand."""
    path.write_text(rendered)
    path.chmod(0o755)


class RemotePaths(NamedTuple):
    output: str
    install: str
    staging: str
    lock: str

    @classmethod
    def derive(cls, work_dir: str, artifact_name: str) -> RemotePaths:
        base = PurePosixPath(work_dir)
        return cls(
            output=str(base / "hpc-jobs" / f"{artifact_name}.out"),
            install=str(base / "install" / artifact_name),
            staging=str(base / "staging" / artifact_name),
            # Not under `staging`: a leg that ships no source still submits.
            lock=str(base / "locks" / artifact_name),
        )


def plan_remote_prefixes(cmake_prefix_path: str) -> tuple[str, list[str]]:
    """(cluster prefix path, local prefixes), each dep prefix at ``$CI_DEPS_DIR/<name>`` in the job."""
    local_prefixes = [p for p in re.split(r"[;:]", cmake_prefix_path) if p]
    remote_prefixes = [f"$CI_DEPS_DIR/{name}" for name in transfer.remote_dep_names(local_prefixes)]
    return ":".join(remote_prefixes), local_prefixes


def deps_path_dirs(matrix_leg: str, on_cluster: Mapping[str, str]) -> list[str]:
    """The dirs the leg's deps declare in add-to-path, under their prefixes on the cluster."""
    deps = (json.loads(matrix_leg).get("_resolved") or {}).get("deps") or [] if matrix_leg else []
    out: list[str] = []
    for dep in deps:
        local = os.path.expandvars(dep["install-path"])
        out += [f"{on_cluster.get(local, local)}/{rel}" for rel in dep.get("add-to-path") or []]
    return out


def deps_env(matrix_leg: str, on_cluster: Mapping[str, str]) -> dict[str, str]:
    """The variables the leg's deps declare in set-env, `{prefix}` being each dep's prefix on the cluster."""
    deps = (json.loads(matrix_leg).get("_resolved") or {}).get("deps") or [] if matrix_leg else []
    out: dict[str, str] = {}
    for dep in deps:
        local = os.path.expandvars(dep["install-path"])
        for name, value in (dep.get("set-env") or {}).items():
            value = value.replace("{prefix}", on_cluster.get(local, local))
            if out.setdefault(name, value) != value:
                raise CIError(f"two deps set {name}: {out[name]!r} and {value!r}")
    return out


def find_active_job_by_name(conn: Any, *, job_name: str, user: str | None) -> int | None:
    """Lowest active jid named ``job_name``, or None (also when ``squeue`` fails).

    Never the ``--comment``: sites rewrite it (ECMWF's sbatch appends ``;Gres=...``).
    """
    states = ",".join(sorted(ACTIVE_STATES))
    argv = ["squeue", "-h", "-n", job_name, "-t", states, "-o", "%i"]
    if user:
        argv += ["-u", user]
    proc = conn.execute(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    stdout, _stderr = proc.communicate()
    if proc.returncode != 0:
        return None
    jids: list[int] = []
    for raw in transfer.output_text(stdout).splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            jids.append(int(line.split("|", 1)[0].strip()))
        except ValueError:
            continue
    if not jids:
        return None
    jids.sort()
    if len(jids) > 1:
        print(f"submit-wait: WARNING: {len(jids)} jobs named {job_name!r} (jids {jids}); reattaching to {jids[0]}.")
    return jids[0]


def submit_or_reattach(
    *,
    site: SlurmSiteLike,
    script_path: Path,
    user: str | None,
    output: str,
    job_name: str,
    after_submit: Callable[[], None] | None = None,
    dryrun: bool = False,
) -> tuple[int, Literal["submitted", "reattached", "dryrun"]]:
    """Reattach to an active job named ``job_name``, else submit and run ``after_submit``."""
    if not dryrun:
        found = find_active_job_by_name(site._connection, job_name=job_name, user=user)
        if found is not None:
            return found, "reattached"

    # troika's `create_output_dir` pre_submit hook only runs through its controller, which we bypass.
    site.create_output_dir(output, dryrun=dryrun)
    if not dryrun:
        transfer.truncate_remote_file(site._connection, path=output)

    jid = site.submit(str(script_path), user, output, dryrun=dryrun)
    if dryrun:
        return -1, "dryrun"
    jid = int(jid)
    if after_submit is not None:
        after_submit()
    return jid, "submitted"


def query_job_status(conn: Any, jid: int) -> tuple[str, str, str] | None:
    """(state, reason, start) from ``squeue``, for display only; None whenever it does not answer."""
    try:
        proc = conn.execute(
            ["squeue", "-h", "-j", str(jid), "-o", "%T|%r|%S"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        stdout, _stderr = proc.communicate()
    except Exception:  # noqa: BLE001 - display only
        return None
    if proc.returncode != 0:
        return None
    lines = [line.strip() for line in transfer.output_text(stdout).splitlines() if line.strip()]
    parts = lines[0].split("|") if lines else []
    if len(parts) != 3:
        return None
    return parts[0], parts[1], parts[2]


def _known(value: str) -> str:
    return "" if value in {"", "None", "N/A", "Unknown", "(null)"} else value


def _clock(stamp: str) -> str:
    """``2026-10-02T13:45:00`` -> ``13:45``; anything else as is."""
    match = re.fullmatch(r"\d{4}-\d{2}-\d{2}T(\d{2}:\d{2}):\d{2}", stamp)
    return match.group(1) if match else stamp


def format_job_status(jid: int, status: tuple[str, str, str], waited: float) -> str:
    state, reason, start = (_known(part) for part in status)
    if state == "RUNNING":
        return f"submit-wait: job {jid} RUNNING" + (f" since {_clock(start)}" if start else "")
    details = [f"({reason})"] if reason else []
    if start:
        details.append(f"est. start {_clock(start)}")
    details.append(f"waiting {int(waited // 60)}m")
    return f"submit-wait: job {jid} {state} " + ", ".join(details)


class _StatusReporter:
    """Prints the job's queue state each guard interval until it runs, then once per change."""

    def __init__(self, conn: Any, jid: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._conn, self._jid, self._clock = conn, jid, clock
        self._since = clock()
        self._last: str | None = None

    def __call__(self) -> None:
        status = query_job_status(self._conn, self._jid)
        if status is None or (status[0] == self._last and status[0] == "RUNNING"):
            return
        self._last = status[0]
        print(format_job_status(self._jid, status, self._clock() - self._since), flush=True)


def wait_for_job(
    *,
    sentinel_waiter: Callable[[float], Verdict | None],
    state_getter: Callable[[], str | None],
    timeout: float = _DEFAULT_WAIT_TIMEOUT,
    guard_interval: float = _DEFAULT_GUARD_INTERVAL,
    jitter: float = 0.1,
    on_tick: Callable[[], None] = lambda: None,
    tick_interval: float | None = None,
) -> Verdict:
    """Block until the sentinel appears, the job leaves the queue, or ``timeout``.

    ``on_tick`` runs before each wait, for display; it must not raise. With ``tick_interval``
    the waits are that short, while the queue is still checked only each guard interval.
    """
    deadline = time.monotonic() + timeout
    next_guard = time.monotonic() + guard_interval * (1.0 + random.uniform(-jitter, jitter))
    while True:
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            return "TIMEOUT"
        on_tick()
        window = min(max(next_guard - now, 0.0), remaining)
        if tick_interval is not None:
            window = min(window, tick_interval)
        verdict = sentinel_waiter(window)
        if verdict is not None:
            return verdict
        if tick_interval is not None and time.monotonic() < next_guard:
            continue
        next_guard = time.monotonic() + guard_interval * (1.0 + random.uniform(-jitter, jitter))
        if state_getter() is None:
            # The sentinel may still be flushing.
            final = sentinel_waiter(_GRACE_SECONDS)
            return final if final is not None else "VANISHED"


def cancel_job(
    *,
    site: SlurmSiteLike,
    script_path: Path,
    output: str,
    jid: int,
    dryrun: bool = False,
) -> tuple[int, str | None]:
    return site.kill(str(script_path), None, output, jid=jid, dryrun=dryrun)


#: A run id becomes a path segment, so no separators or shell metacharacters.
_SAFE_RUN_ID: Final = re.compile(r"^[A-Za-z0-9._-]+$")
_ENV_NAME: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def parse_job_env(lines: str) -> dict[str, str]:
    """``KEY=VALUE`` lines for the job. A value is exported in double quotes, so ``$VAR`` expands on the cluster."""
    env: dict[str, str] = {}
    for line in lines.splitlines():
        if not line.strip():
            continue
        name, sep, value = line.strip().partition("=")
        if not sep or not _ENV_NAME.fullmatch(name):
            raise CIError(f"--env line {line!r} is not KEY=VALUE with KEY a shell variable name")
        if name.startswith("CI_"):
            raise CIError(f"--env {name}: CI_* names are set by the job wrapper")
        if any(c in value for c in '"\\`'):
            raise CIError(f'--env {name}: the value may not contain ", \\ or `')
        env[name] = value
    return env


#: Dirs of the legacy CI and CD in $SCRATCH that stay in use, so that only their entries age.
GC_SCRATCH_SUBDIRS: Final = ("github-artifacts-cache", "dry-run-install")
#: The system's purge dir in $SCRATCH, which the user may not remove.
_EC_PURGE: Final = ".ec_purge"


def run_gc(
    conn: Any, *, remote_work_dir: str, older_than_days: int, dryrun: bool = False, scratch_dir: str | None = None
) -> None:
    """Sweep what the work dir's subdirs hold and, with ``scratch_dir``, everything next to the work dir."""
    work_dir = remote_work_dir.rstrip("/")
    sweeps = [(work_dir, 2, "")]
    if scratch_dir:
        scratch = scratch_dir.rstrip("/")
        if PurePosixPath(work_dir).parent != PurePosixPath(scratch):
            raise CIError(f"gc: the work dir {work_dir} is not directly under the scratch dir {scratch}")
        sweeps += [(f"{scratch}/{sub}", 1, "") for sub in GC_SCRATCH_SUBDIRS]
        kept = (PurePosixPath(work_dir).name, _EC_PURGE)
        sweeps.append((scratch, 1, "".join(f"! -name {shlex.quote(name)} " for name in kept)))
    # -print in both modes: the listing is what gets counted.
    action = "-print" if dryrun else "-print -exec rm -rf {} +"
    failures: list[str] = []
    for base, depth, keep in sweeps:
        # The trailing slash makes find follow a symlink, as /scratch/$USER is one.
        quoted = shlex.quote(f"{base}/")
        # -mmin, not -mtime: -mtime +1 rounds the age down to whole days and so spares 47 hours.
        find = f"find {quoted} -mindepth {depth} -maxdepth {depth} {keep}-mmin +{older_than_days * 1440} {action}"
        proc = conn.execute(
            ["bash", "-c", f"if test -d {quoted}; then {find}; fi"], stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        stdout, stderr = proc.communicate()
        listing = transfer.output_text(stdout).strip()
        count = len(listing.splitlines()) if listing else 0
        verb = "would remove" if dryrun else "removed"
        if proc.returncode != 0:
            detail = transfer.output_text(stderr).strip()[-2000:]
            failures.append(f"GC of {base} failed (exit {proc.returncode}): {detail}")
            continue
        print(f"gc: {base}: {verb} {count} entries")
        if dryrun and keep:
            print(listing)
    if failures:
        raise CIError("\n".join(failures))


def drop_staging(conn: Any, paths: RemotePaths, *, run_id: str) -> None:
    """Free the staging tree once its job is over; the artifact cache is S3, so nothing reads it again.

    Under the submit lock: a peer submitting a new job must not see the marker, skip shipping, and lose it.
    """
    try:
        with transfer.remote_lock(
            conn, lock_dir=paths.lock, run_id=run_id, what="cleanup", subject=PurePosixPath(paths.staging).name
        ):
            transfer.remove_tree(conn, remote_dir=paths.staging)
    except CIError as exc:
        print(f"::warning::submit-wait: could not remove {paths.staging}; the nightly gc will: {exc}")


def report_quota(conn: Any, path: str) -> None:
    """Shows blocks and files: "Disk quota exceeded" is raised for either. Lustre first, then quota(1)."""
    q = shlex.quote(path)
    probe = f'lfs quota -h -u "$USER" {q} 2>/dev/null || quota -s 2>/dev/null || echo "no quota tool found"'
    proc = conn.execute(["bash", "-c", probe], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    stdout, _ = proc.communicate()
    print(stdout.decode(errors="replace").rstrip() if isinstance(stdout, bytes) else str(stdout).rstrip())


def _install_cancel_handler(site: SlurmSiteLike, script_path: Path, output: str, jid: int) -> None:
    def handler(signum: int, frame: FrameType | None) -> None:
        print(f"submit-wait: received signal {signum}; cancelling HPC job {jid}...")
        try:
            cancel_job(site=site, script_path=script_path, output=output, jid=jid)
        except Exception as exc:  # best-effort: never mask the cancellation itself
            print(f"submit-wait: cancel of job {jid} failed: {exc}")
        raise SystemExit(130)

    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)


def stop_local_submitters(
    artifact_name: str, *, command: str = "submit-wait", proc_root: Path = Path("/proc"), timeout: float = 30.0
) -> None:
    """SIGTERM this artifact's (or job name's) ``command`` processes and wait for them to exit.

    A cancelled container step leaves its process running without a signal; stopped here, it can no
    longer submit after the cancel, and one that already submitted cancels its own job.
    """
    pids: list[int] = []
    for cmdline in proc_root.glob("[0-9]*/cmdline"):
        try:
            argv = cmdline.read_bytes().split(b"\0")
        except OSError:
            continue
        if command.encode() in argv and artifact_name.encode() in argv and int(cmdline.parent.name) != os.getpid():
            pids.append(int(cmdline.parent.name))
    for pid in pids:
        print(f"cancel: stopping {command} (pid {pid})")
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
    deadline = time.monotonic() + timeout
    while pids and time.monotonic() < deadline:
        pids = [pid for pid in pids if (proc_root / str(pid)).exists()]
        time.sleep(0.5)


def _remote_sentinel_waiter(conn: Any, output: str, jid: int) -> Callable[[float], Verdict | None]:
    """Only a sentinel naming ``jid`` counts; the window is bounded remotely, as a local kill leaves tail/grep alive."""
    pattern = jobscript.sentinel_regex(jid)
    quoted_output = shlex.quote(output)
    quoted_pattern = shlex.quote(pattern)

    def wait(seconds: float) -> Verdict | None:
        window = max(1, int(seconds))
        pipeline = f"timeout {window} tail -F -n +1 {quoted_output} 2>/dev/null | grep -m1 -E {quoted_pattern}"
        proc = conn.execute(["bash", "-c", pipeline], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            # Backstop for a wedged connection.
            stdout, _stderr = proc.communicate(timeout=window + _WAITER_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            return None
        if proc.returncode != 0:
            return None
        matched = transfer.output_text(stdout)
        if jobscript.SENTINEL_SUCCESS in matched:
            return "SUCCESS"
        if jobscript.SENTINEL_FAILURE in matched:
            return "FAILURE"
        return None

    return wait


def last_stage(conn: Any, output: str) -> str | None:
    """The last ``ci-stage:`` marker the recipe wrote; None when there is none or the output is unreadable."""
    pipeline = f"grep -E {shlex.quote('^' + jobscript.STAGE_MARKER)} {shlex.quote(output)} | tail -n 1"
    try:
        proc = conn.execute(["bash", "-c", pipeline], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        stdout, _ = proc.communicate()
    except Exception:  # noqa: BLE001 - the stage only decorates the message
        return None
    line = transfer.output_text(stdout).strip()
    return line.removeprefix(jobscript.STAGE_MARKER).strip() or None


def _echo_remote_output(conn: Any, output: str) -> None:
    try:
        proc = conn.execute(["cat", output], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        stdout, _ = proc.communicate()
    except Exception as exc:  # noqa: BLE001 - never let log retrieval mask the verdict
        print(f"submit-wait: could not read job output {output}: {exc}")
        return
    text = transfer.output_text(stdout)
    print(f"----- HPC job output ({output}) -----")
    print(text, end="" if text.endswith("\n") else "\n")
    print("----- end HPC job output -----")


def _stream_job_output(conn: Any, output: str, jid: int) -> Any:
    """Display only. troika sends ``stdout=None`` to /dev/null, so pass the runner's stdout."""
    ceiling = int(_DEFAULT_WAIT_TIMEOUT + _WAITER_GRACE_SECONDS)
    quoted_output = shlex.quote(output)
    sed_quit = f"/{jobscript.sentinel_regex(jid)}/q"
    # -E: in BRE the pattern's `(`, `|` and `)` are literals.
    pipeline = f"timeout {ceiling} tail -F -n +1 {quoted_output} 2>/dev/null | sed -E '{sed_quit}'"
    sys.stdout.flush()
    return conn.execute(["bash", "-c", pipeline], stdout=sys.stdout)


def _stop_stream(proc: Any) -> None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001 - escalate to kill; never raise from cleanup
                proc.kill()
    except Exception:  # noqa: BLE001 - a streamer that cannot be stopped must not fail the build
        pass
    sys.stdout.flush()


def _site_options(command: Callable[..., Any]) -> Callable[..., Any]:
    for option in reversed(
        [
            click.option("--site", "site_name", required=True, help="Troika site name (see troika-config.yml)"),
            click.option(
                "--troika-config", "troika_config", default=None, help="Path to troika config (default: packaged)"
            ),
            click.option("--troika-user", "troika_user", default=None, help="Remote/scheduler user for troika"),
        ]
    ):
        command = option(command)
    return command


def _resolve_reported(command: str, conn: Any, remote_dir: str) -> str:
    resolved = resolve_remote_path(conn, remote_dir)
    if resolved != remote_dir:
        print(f"{command}: remote dir {remote_dir!r} -> {resolved}")
    return resolved


@click.group(help="Submit / wait / cancel a SLURM build job via troika.")
def main() -> None:
    pass


@main.command("render", help="Render a .j2 job-script against a matrix leg and print it. No cluster needed.")
@click.option("--job-script", "job_script", required=True, help="Path to the repo's .ci/hpc/build-<toolchain>.sh[.j2]")
@click.option("--matrix-leg", "matrix_leg", default="", help="The matrix leg as JSON (the render context)")
@click.option("--artifact-name", "artifact_name", default="", help="Value for the template's `artifact_name`")
def render(job_script: str, matrix_leg: str, artifact_name: str) -> None:
    path = Path(job_script)
    if not path.is_file():
        raise CIError(f"--job-script does not exist: {path}")
    sys.stdout.write(resolve_recipe(path, matrix_leg=matrix_leg, artifact_name=artifact_name))


@main.command("submit-wait", help="Submit (or reattach to) a build job and wait for it to finish.")
@_site_options
@click.option("--job-script", "job_script", required=True, help="Path to the repo's .ci/hpc/build-<toolchain>.sh")
@click.option("--artifact-name", "artifact_name", required=True, help="Artifact name (identity, job-name + cache key)")
@click.option(
    "--remote-work-dir",
    "remote_work_dir",
    required=True,
    help="Cluster work dir, on a compute-node-visible FS. May name cluster variables "
    "(e.g. '$SCRATCH/github-ci'); they are expanded on the cluster, not here.",
)
@click.option(
    "--local-install-path",
    "local_install_path",
    required=True,
    help="Runner-local dir the built tree is fetched into (published + cache path)",
)
@click.option("--source-dir", "source_dir", default="", help="Runner-local checkout tarred and shipped to the cluster")
@click.option(
    "--run-id",
    "run_id",
    default="",
    help=(
        "Unique id of this submission (<gh-run-id>-<attempt>); names the local "
        "source tarball and the node-local source dir"
    ),
)
@click.option(
    "--marker-wait-timeout",
    "marker_wait_timeout",
    type=int,
    default=jobscript.DEFAULT_MARKER_WAIT_TIMEOUT,
    help="Seconds the job waits for the source-transfer marker before failing",
)
@click.option("--tar-dir", "tar_dir", required=True, help="Runner-local scratch dir for shipped/fetched tarballs")
@click.option(
    "--matrix-leg",
    "matrix_leg",
    default="",
    help="The matrix leg as JSON; the render context for a .j2 job-script. Ignored for any other recipe.",
)
@click.option("--cmake-prefix-path", "cmake_prefix_path", default="", help="Resolved dependency prefixes")
@click.option("--env", "job_env", default="", help="KEY=VALUE lines exported in the job; $VAR expands on the cluster")
@click.option(
    "--sccache-binary",
    "sccache_binary",
    default="",
    help="Runner-local sccache, shipped with the source; the job uses the SCCACHE_*/AWS_* of this environment.",
)
@click.option("--dryrun", is_flag=True, default=False, help="Render + go through troika in dry-run mode; do not submit")
@click.option(
    "--no-publish",
    "no_publish",
    is_flag=True,
    default=False,
    help="Test-only: run the job for its pass/fail, skip the artifact cache check and fetch no install tree.",
)
def submit_wait(
    site_name: str,
    troika_config: str | None,
    troika_user: str | None,
    job_script: str,
    artifact_name: str,
    remote_work_dir: str,
    local_install_path: str,
    source_dir: str,
    run_id: str,
    marker_wait_timeout: int,
    tar_dir: str,
    matrix_leg: str,
    cmake_prefix_path: str,
    job_env: str,
    sccache_binary: str,
    dryrun: bool,
    no_publish: bool,
) -> None:
    env = parse_job_env(job_env)
    if run_id and not _SAFE_RUN_ID.fullmatch(run_id):
        raise CIError(
            f"--run-id {run_id!r} is not a safe path segment (expected {_SAFE_RUN_ID.pattern}). "
            "It names a tarball and remote directories, so a separator or metacharacter in it "
            "would write outside the intended paths."
        )

    packages = batch_packages(matrix_leg)
    batch = "true" if packages else "false"

    def cache_hit() -> bool:
        names = list(packages.values()) or [artifact_name]
        if dryrun or no_publish or not all(s3_store.object_exists(n) for n in names):
            return False
        print(f"submit-wait: {', '.join(repr(n) for n in names)} already in the store — skipping build (cache hit).")
        write_outputs({"install-path": local_install_path, "cache-hit": "true", "batch": batch})
        return True

    if cache_hit():
        return

    repo_script = Path(job_script)
    if not repo_script.is_file():
        raise CIError(f"--job-script does not exist: {repo_script}")
    # Before load_site: a template that cannot render costs no ssh round-trip.
    recipe = resolve_recipe(repo_script, matrix_leg=matrix_leg, artifact_name=artifact_name)

    site = load_site(site_name, config_path=troika_config, user=troika_user)
    if not dryrun:
        ensure_batch_site(site, site_name)

    resolved_work_dir = _resolve_reported("submit-wait", site._connection, remote_work_dir)
    paths = RemotePaths.derive(resolved_work_dir, artifact_name)

    ships_source = bool(source_dir and run_id)
    sccache = ships_source and bool(sccache_binary) and sccache_wanted(matrix_leg)
    if ships_source:
        remote_cmake_prefix, local_prefixes = plan_remote_prefixes(cmake_prefix_path)
    else:
        remote_cmake_prefix, local_prefixes = cmake_prefix_path, []
    job_name = jobscript.job_name_for(artifact_name)
    on_cluster = dict(zip(local_prefixes, remote_cmake_prefix.split(":"))) if local_prefixes else {}
    path_dirs = deps_path_dirs(matrix_leg, on_cluster)
    dep_env = deps_env(matrix_leg, on_cluster)
    rendered = jobscript.render_job_script(
        repo_script=recipe,
        output_path=paths.output,
        cmake_prefix_path=remote_cmake_prefix,
        install_path=paths.install,
        job_name=job_name,
        staging_dir=paths.staging if ships_source else None,
        run_id=run_id if ships_source else None,
        marker_wait_timeout=marker_wait_timeout,
        env=env,
        packages=list(packages),
        path_dirs=path_dirs,
        dep_env=dep_env,
        sccache=sccache,
        ships_deps=bool(local_prefixes),
    )
    print(f"::group::Job script submitted for {artifact_name} (from {repo_script})")
    print(rendered)
    print("::endgroup::")
    # Render next to the repo script so troika's copy_script picks it up locally.
    script_path = repo_script.parent / f"job-{artifact_name}.sh"
    write_job_script(script_path, rendered)

    def shipped() -> bool:
        if not transfer.marker_exists(site._connection, staging_dir=paths.staging):
            return False
        print(f"submit-wait: staging for '{artifact_name}' is already complete; not re-shipping.")
        return True

    def ship_for(this_run_id: str) -> None:
        """Never reset a staging dir a running job reads; skipping is safe as the name embeds SHA and deps hash."""
        if shipped():
            return
        with transfer.ship_lock(site._connection, staging_dir=paths.staging, run_id=this_run_id):
            if shipped():
                return
            extra_files: list[tuple[str, str, int]] = []
            env_file = Path(tar_dir) / f"{this_run_id}.{jobscript.SCCACHE_ENV_NAME}"
            if sccache:
                Path(tar_dir).mkdir(parents=True, exist_ok=True)
                env_file.unlink(missing_ok=True)
                with os.fdopen(os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                    f.write(jobscript.sccache_env_file(os.environ))
                extra_files = [
                    (sccache_binary, f"{jobscript.SCCACHE_BIN_DIR}/sccache", 0o755),
                    (str(env_file), jobscript.SCCACHE_ENV_NAME, 0o600),
                ]
            try:
                transfer.ship_source(
                    site._connection,
                    local_source_dir=source_dir,
                    staging_dir=paths.staging,
                    run_id=this_run_id,
                    tar_dir=tar_dir,
                    local_prefixes=local_prefixes,
                    extra_files=extra_files,
                )
            finally:
                env_file.unlink(missing_ok=True)

    # Serialise submit per artifact: the reattach check is check-then-act on a
    # shared scheduler. Lock order is always submit -> ship.
    with transfer.remote_lock(
        site._connection,
        lock_dir=paths.lock,
        run_id=run_id or artifact_name,
        what="submit",
        subject=artifact_name,
        dryrun=dryrun,
    ):
        # A peer may have published while we waited for the lock.
        if cache_hit():
            return

        jid, action = submit_or_reattach(
            site=site,
            script_path=script_path,
            user=troika_user,
            output=paths.output,
            job_name=job_name,
            after_submit=(lambda: ship_for(run_id)) if ships_source else None,
            dryrun=dryrun,
        )
    if dryrun:
        print(f"submit-wait: dry run complete; rendered {script_path} (no job submitted).")
        return

    if action == "reattached" and ships_source:
        # The submitting runner may have died before shipping.
        ship_for(run_id)

    _install_cancel_handler(site, script_path, paths.output, jid)

    print(f"submit-wait: {action} job {jid} for '{artifact_name}' on site '{site_name}'. Waiting for completion...")
    print(f"submit-wait: --- live job output ({paths.output}) ---")
    streamer = _stream_job_output(site._connection, paths.output, jid)
    try:
        verdict = wait_for_job(
            sentinel_waiter=_remote_sentinel_waiter(site._connection, paths.output, jid),
            state_getter=lambda: site._get_state(jid, strict=False),
            on_tick=_StatusReporter(site._connection, jid),
            tick_interval=_STATUS_INTERVAL,
        )
    finally:
        _stop_stream(streamer)
    print("submit-wait: --- end live job output ---")

    # Without a sentinel the streamer may not have shown everything.
    if verdict in ("VANISHED", "TIMEOUT"):
        _echo_remote_output(site._connection, paths.output)

    # A timed-out wait leaves the job running.
    if ships_source and verdict != "TIMEOUT":
        drop_staging(site._connection, paths, run_id=run_id)

    if verdict == "SUCCESS":
        if no_publish:
            print(f"submit-wait: job {jid} finished successfully (test-only; nothing to publish).")
            return
        print(f"submit-wait: job {jid} finished successfully. Fetching install tree...")
        for remote, local in [(f"{paths.install}/{p}", f"{local_install_path}/{p}") for p in packages] or [
            (paths.install, local_install_path)
        ]:
            transfer.fetch_install(
                site._connection, remote_install_dir=remote, local_install_dir=local, tar_dir=tar_dir
            )
        write_outputs({"install-path": local_install_path, "cache-hit": "false", "batch": batch})
        return

    failure = "the build reported a failure"
    if verdict == "FAILURE" and (stage := last_stage(site._connection, paths.output)):
        failure += f" in stage '{stage}'"
    detail = {
        "FAILURE": failure,
        "VANISHED": "the job left the scheduler without reporting success (killed / cancelled / node failure)",
        "TIMEOUT": "the wait timed out",
    }[verdict]
    raise CIError(f"HPC job {jid} for '{artifact_name}' did not succeed: {detail}. Job output: {paths.output}")


@main.command("cancel", help="Cancel the active job for an artifact (used on workflow cancellation).")
@_site_options
@click.option("--artifact-name", "artifact_name", required=True, help="Artifact whose job should be cancelled")
@click.option(
    "--remote-work-dir",
    "remote_work_dir",
    required=True,
    help="Cluster work dir, as given to submit-wait. May name cluster variables (e.g. '$SCRATCH/github-ci').",
)
def cancel(
    site_name: str,
    troika_config: str | None,
    troika_user: str | None,
    artifact_name: str,
    remote_work_dir: str,
) -> None:
    stop_local_submitters(artifact_name)
    site = load_site(site_name, config_path=troika_config, user=troika_user)
    output = RemotePaths.derive(_resolve_reported("cancel", site._connection, remote_work_dir), artifact_name).output
    found = find_active_job_by_name(site._connection, job_name=jobscript.job_name_for(artifact_name), user=troika_user)
    if found is None:
        print(f"cancel: no active job for '{artifact_name}'; nothing to cancel.")
        return
    # troika's kill() takes a script path; with an explicit jid a placeholder is fine.
    _, status = cancel_job(site=site, script_path=Path(f"job-{artifact_name}.sh"), output=output, jid=found)
    print(f"cancel: requested cancellation of job {found} for '{artifact_name}' (status: {status}).")


@main.command("gc", help="Remove per-artifact trees under the cluster work dir older than N days.")
@_site_options
@click.option(
    "--remote-work-dir",
    "remote_work_dir",
    required=True,
    help="Cluster work dir to sweep. May name cluster variables (e.g. '$SCRATCH/github-ci').",
)
@click.option(
    "--scratch-dir",
    "scratch_dir",
    default=None,
    help="Parent of the work dir, whose other entries are swept too (e.g. '$SCRATCH').",
)
@click.option("--older-than-days", "older_than_days", type=int, default=1, help="Age threshold in days (default: 1)")
@click.option("--dryrun", is_flag=True, default=False, help="List what would be removed; delete nothing")
def gc(
    site_name: str,
    troika_config: str | None,
    troika_user: str | None,
    remote_work_dir: str,
    scratch_dir: str | None,
    older_than_days: int,
    dryrun: bool,
) -> None:
    site = load_site(site_name, config_path=troika_config, user=troika_user)
    resolved = resolve_remote_path(site._connection, remote_work_dir)
    scratch = resolve_remote_path(site._connection, scratch_dir) if scratch_dir else None
    print("gc: quota before:")
    report_quota(site._connection, resolved)
    try:
        run_gc(
            site._connection,
            remote_work_dir=resolved,
            older_than_days=older_than_days,
            dryrun=dryrun,
            scratch_dir=scratch,
        )
    finally:
        print("gc: quota after:")
        report_quota(site._connection, resolved)


def _require_nested_remote_path(command: str, remote_dir: str, resolved: str) -> None:
    """Refuse a path directly under / (usually an unset HPC_CI_REMOTE_WORK_DIR); fetch-tree only reads."""
    if resolved.strip("/").count("/") >= 1:
        return
    detail = f"{resolved!r}" if resolved == remote_dir else f"{resolved!r} (from {remote_dir!r})"
    raise CIError(
        f"{command}: refusing a top-level cluster path: {detail}. A path directly under / is almost "
        "always an unset work-dir variable — set vars.HPC_CI_REMOTE_WORK_DIR (e.g. '$SCRATCH/github-ci') "
        "so the path lands under it."
    )


@main.command("fetch-tree", help="Copy a directory a job produced off the cluster back to the runner.")
@_site_options
@click.option(
    "--remote-dir",
    "remote_dir",
    required=True,
    help="Source directory on the cluster to fetch. May name cluster variables (e.g. '$SCRATCH/ref'); "
    "expanded on the cluster, not on the runner.",
)
@click.option("--local-dir", "local_dir", required=True, help="Runner-local directory to unpack the tree into")
@click.option("--tar-dir", "tar_dir", required=True, help="Runner-local scratch dir for the transferred tarball")
@click.option("--dryrun", is_flag=True, default=False, help="Resolve the remote path but transfer nothing")
def fetch_tree_cmd(
    site_name: str,
    troika_config: str | None,
    troika_user: str | None,
    remote_dir: str,
    local_dir: str,
    tar_dir: str,
    dryrun: bool,
) -> None:
    site = load_site(site_name, config_path=troika_config, user=troika_user)
    resolved = _resolve_reported("fetch-tree", site._connection, remote_dir)
    transfer.fetch_tree(site._connection, remote_dir=resolved, local_dir=local_dir, tar_dir=tar_dir, dryrun=dryrun)
    if dryrun:
        print(f"fetch-tree: dry run; would fetch {resolved} -> {local_dir}")
        return
    write_outputs({"local-dir": local_dir})
    print(f"fetch-tree: fetched {resolved} -> {local_dir}")


@main.command("push-tree", help="Copy a runner-local directory up to a directory on the cluster.")
@_site_options
@click.option("--local-dir", "local_dir", required=True, help="Source directory on the runner to push")
@click.option(
    "--remote-dir",
    "remote_dir",
    required=True,
    help="Destination directory on the cluster. May name cluster variables (e.g. '$SCRATCH/inputs'); "
    "expanded on the cluster, not on the runner.",
)
@click.option("--tar-dir", "tar_dir", required=True, help="Runner-local scratch dir for the transferred tarball")
@click.option(
    "--unpack/--no-unpack", default=True, help="Unpack on the cluster, or only send the tarball for a job to unpack"
)
@click.option("--dryrun", is_flag=True, default=False, help="Resolve the remote path but transfer nothing")
def push_tree_cmd(
    site_name: str,
    troika_config: str | None,
    troika_user: str | None,
    local_dir: str,
    remote_dir: str,
    tar_dir: str,
    unpack: bool,
    dryrun: bool,
) -> None:
    site = load_site(site_name, config_path=troika_config, user=troika_user)
    resolved = _resolve_reported("push-tree", site._connection, remote_dir)
    _require_nested_remote_path("push-tree", remote_dir, resolved)
    tarball = transfer.push_tree(
        site._connection, local_dir=local_dir, remote_dir=resolved, tar_dir=tar_dir, unpack=unpack, dryrun=dryrun
    )
    target = resolved if unpack else tarball
    if dryrun:
        print(f"push-tree: dry run; would push {local_dir} -> {target}")
        return
    write_outputs({"remote-dir": resolved, "tarball": tarball})
    print(f"push-tree: pushed {local_dir} -> {target}")


@main.command(
    "remove-tree",
    help="Remove a directory a job left on the cluster (call on success to reclaim scratch).",
)
@_site_options
@click.option(
    "--remote-dir",
    "remote_dir",
    required=True,
    help="Directory on the cluster to remove. May name cluster variables (e.g. '$SCRATCH/out'); "
    "expanded on the cluster, not on the runner.",
)
@click.option("--dryrun", is_flag=True, default=False, help="Resolve the remote path but remove nothing")
def remove_tree_cmd(
    site_name: str,
    troika_config: str | None,
    troika_user: str | None,
    remote_dir: str,
    dryrun: bool,
) -> None:
    site = load_site(site_name, config_path=troika_config, user=troika_user)
    resolved = _resolve_reported("remove-tree", site._connection, remote_dir)
    _require_nested_remote_path("remove-tree", remote_dir, resolved)
    transfer.remove_tree(site._connection, remote_dir=resolved, dryrun=dryrun)
    if dryrun:
        print(f"remove-tree: dry run; would remove {resolved}")
        return
    print(f"remove-tree: removed {resolved}")


def _program_options(command: Callable[..., Any]) -> Callable[..., Any]:
    """``run`` and ``env`` are read from the environment too, keeping secrets off the runner's command lines."""
    for option in reversed(
        [
            click.option("--site", "site_name", required=True, help="Troika site name (see troika-config.yml)"),
            click.option("--troika-config", "troika_config", default=None, help="Path to troika config"),
            click.option("--run", "run", default="", envvar="HPC_RUN", help="Inline bash; or --script"),
            click.option("--script", "script", default="", help="Runner-local bash script; or --run"),
            click.option(
                "--args", "args", default="", help="Arguments, split like a shell does; safe ones may name variables"
            ),
            click.option("--modules", "modules", default="", help="Modules loaded first"),
            click.option("--env", "job_env", default="", envvar="HPC_ENV", help="KEY=VALUE lines, exported as given"),
            click.option(
                "--working-directory",
                "working_directory",
                default="",
                help="Cluster directory to cd into; empty: the job's directory, created if missing",
            ),
            click.option(
                "--cleanup", is_flag=True, default=False, help="After a success, remove the job's default directory"
            ),
            click.option(
                "--remote-work-dir",
                "remote_work_dir",
                default="",
                envvar="HPC_CI_REMOTE_WORK_DIR",
                help="Cluster work dir, e.g. '$SCRATCH/github-ci'; holds runs/ and hpc-jobs/",
            ),
            click.option("--dryrun", is_flag=True, default=False, help="Print the program; run nothing"),
        ]
    ):
        command = option(command)
    return command


def _working_directory(working_directory: str, remote_work_dir: str) -> tuple[str, bool]:
    """(directory, whether to create it): an explicit one must exist."""
    if working_directory:
        return working_directory, False
    return login.default_run_dir(remote_work_dir, os.environ), True


def _cleanup_target(command: str, conn: Any, working_directory: str, remote_work_dir: str) -> str:
    """The resolved job directory. Refused for any other, as removing a given directory is too easily wrong."""
    default = login.default_run_dir(remote_work_dir, os.environ)
    resolved = _resolve_reported(command, conn, working_directory)
    if working_directory != default and resolved != resolve_remote_path(conn, default):
        raise CIError(
            f"{command}: cleanup removes only the job's default directory ({default}), "
            f"not {working_directory!r}; use remove-hpc-tree for that."
        )
    _require_nested_remote_path(command, working_directory, resolved)
    return resolved


def _body(run: str, script: str) -> str:
    if script and not Path(script).is_file():
        raise CIError(f"--script does not exist: {script}")
    return login.body_of(run=run, script_text=Path(script).read_text() if script else "")


@main.command("exec-login", help="Run a program in a login shell on the cluster; it travels over ssh's stdin.")
@_program_options
def exec_login(
    site_name: str,
    troika_config: str | None,
    run: str,
    script: str,
    args: str,
    modules: str,
    job_env: str,
    working_directory: str,
    cleanup: bool,
    remote_work_dir: str,
    dryrun: bool,
) -> None:
    body = _body(run, script)
    env = login.parse_env(job_env)
    argv = shlex.split(args)
    directory, create = _working_directory(working_directory, remote_work_dir)

    def program(values: Mapping[str, str]) -> str:
        return login.login_program(
            body=body, modules=modules, env=values, working_directory=directory, create=create, args=argv
        )

    if dryrun:
        print(program({name: "***" for name in env}), end="")
        return
    site = load_site(site_name, config_path=troika_config)
    target = _cleanup_target("execute-on-hpc-login", site._connection, directory, remote_work_dir) if cleanup else None
    returncode = login.execute(site._connection, program(env))
    if returncode != 0:
        print(f"::error::execute-on-hpc-login: exit status {returncode} on {site_name}")
        sys.exit(returncode)
    if target:
        transfer.remove_tree(site._connection, remote_dir=target)
        print(f"execute-on-hpc-login: removed {target}")


@main.command("submit-run", help="Submit a program as a SLURM job, stream its output and wait for it.")
@_program_options
@click.option("--sbatch", "sbatch", default="", help="#SBATCH lines, or bare options such as --qos=nf")
@click.option("--job-name", "job_name", required=True, help="Unique SLURM job name; cancel-run finds the job by it")
@click.option("--timeout", "timeout_minutes", type=int, default=_DEFAULT_WAIT_TIMEOUT // 60, help="Minutes to wait")
def submit_run(
    site_name: str,
    troika_config: str | None,
    run: str,
    script: str,
    args: str,
    modules: str,
    job_env: str,
    working_directory: str,
    cleanup: bool,
    remote_work_dir: str,
    dryrun: bool,
    sbatch: str,
    job_name: str,
    timeout_minutes: int,
) -> None:
    body = _body(run, script)
    env = login.parse_env(job_env)
    login.check_job_name(job_name)
    if not remote_work_dir:
        raise CIError(
            "submit-run: no work dir for the job script and output: set HPC_CI_REMOTE_WORK_DIR from "
            "vars.HPC_CI_REMOTE_WORK_DIR in the workflow's env"
        )
    directory, create = _working_directory(working_directory, remote_work_dir)
    site = load_site(site_name, config_path=troika_config)
    if not dryrun:
        ensure_batch_site(site, site_name)
    target = _cleanup_target("submit-run", site._connection, directory, remote_work_dir) if cleanup else None
    work_dir = _resolve_reported("submit-run", site._connection, remote_work_dir)
    _require_nested_remote_path("submit-run", remote_work_dir, work_dir)
    jobs_dir = f"{work_dir}/hpc-jobs"
    output = f"{jobs_dir}/{job_name}.out"
    rendered = login.job_script(
        body=body,
        args=shlex.split(args),
        sbatch=sbatch,
        output=output,
        job_name=job_name,
        modules=modules,
        env=env,
        working_directory=directory,
        create=create,
    )
    print(f"::group::Job script for {job_name}")
    print(rendered, end="")
    print("::endgroup::")
    with tempfile.TemporaryDirectory() as tmp:
        script_path = Path(tmp) / f"{job_name}.sh"
        write_job_script(script_path, rendered)
        jid, action = submit_or_reattach(
            site=site, script_path=script_path, user=None, output=output, job_name=job_name, dryrun=dryrun
        )
    if dryrun:
        print("submit-run: dry run complete (no job submitted).")
        return

    _install_cancel_handler(site, script_path, output, jid)
    print(f"submit-run: {action} job {jid} on site '{site_name}'. Waiting for completion...")
    print(f"submit-run: --- live job output ({output}) ---")
    streamer = _stream_job_output(site._connection, output, jid)
    try:
        verdict = wait_for_job(
            sentinel_waiter=_remote_sentinel_waiter(site._connection, output, jid),
            state_getter=lambda: site._get_state(jid, strict=False),
            timeout=timeout_minutes * 60,
            on_tick=_StatusReporter(site._connection, jid),
            tick_interval=_STATUS_INTERVAL,
        )
    finally:
        _stop_stream(streamer)
    print("submit-run: --- end live job output ---")
    if verdict in ("VANISHED", "TIMEOUT"):
        _echo_remote_output(site._connection, output)
    if verdict == "TIMEOUT":
        try:
            _, status = cancel_job(site=site, script_path=script_path, output=output, jid=jid)
            print(f"submit-run: cancelled job {jid} after the timeout (status: {status}).")
        except Exception as exc:  # noqa: BLE001 - the timeout is the error to report
            print(f"::warning::submit-run: could not cancel job {jid} after the timeout: {exc}")
    if verdict == "SUCCESS":
        # troika copies the script next to the output.
        site._connection.execute(["rm", "-f", output, f"{jobs_dir}/{job_name}.sh"]).communicate()
        print(f"submit-run: job {jid} finished successfully.")
        if target:
            transfer.remove_tree(site._connection, remote_dir=target)
            print(f"submit-run: removed {target}")
        return
    detail = {
        "FAILURE": "the job exited non-zero",
        "VANISHED": "the job left the scheduler without reporting (killed / cancelled / node failure)",
        "TIMEOUT": f"the wait timed out after {timeout_minutes} minutes",
    }[verdict]
    raise CIError(f"HPC job {jid} ({job_name}) did not succeed: {detail}. Job output: {output}")


@main.command("cancel-run", help="Cancel the job submit-run submitted (used on workflow cancellation).")
@click.option("--site", "site_name", required=True, help="Troika site name (see troika-config.yml)")
@click.option("--troika-config", "troika_config", default=None, help="Path to troika config")
@click.option("--job-name", "job_name", required=True, help="The job name given to submit-run")
def cancel_run(site_name: str, troika_config: str | None, job_name: str) -> None:
    stop_local_submitters(job_name, command="submit-run")
    site = load_site(site_name, config_path=troika_config)
    found = find_active_job_by_name(site._connection, job_name=login.check_job_name(job_name), user=None)
    if found is None:
        print(f"cancel-run: no active job named '{job_name}'; nothing to cancel.")
        return
    _, status = cancel_job(site=site, script_path=Path(f"{job_name}.sh"), output="", jid=found)
    print(f"cancel-run: requested cancellation of job {found} ({job_name}) (status: {status}).")


if __name__ == "__main__":
    main()
