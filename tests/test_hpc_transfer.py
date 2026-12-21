# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Runner<->cluster transfers, run against the local filesystem."""

from __future__ import annotations

import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any, Final

import pytest
from conftest import FakeProc

from ci_infrastructure._errors import CIError
from ci_infrastructure.hpc import jobscript, transfer
from ci_infrastructure.hpc.site import ensure_batch_site, load_site


class FakeConnection:
    """Records execute/sendfile/getfile calls; execute returns a canned proc."""

    def __init__(self, exec_returncode: int = 0, exec_stderr: bytes = b"") -> None:
        self.executed: list[list[str]] = []
        self.sent: list[tuple[str, str]] = []
        self.fetched: list[tuple[str, str]] = []
        self._exec_returncode = exec_returncode
        self._exec_stderr = exec_stderr

    def execute(self, command: Any, stdout: Any = None, stderr: Any = None, dryrun: bool = False) -> FakeProc:
        self.executed.append([str(c) for c in command])
        return FakeProc(returncode=self._exec_returncode, stderr=self._exec_stderr)

    def sendfile(self, src: Any, dst: Any, dryrun: bool = False) -> None:
        self.sent.append((str(src), str(dst)))

    def getfile(self, src: Any, dst: Any, dryrun: bool = False) -> None:
        self.fetched.append((str(src), str(dst)))


class CopyingConnection(FakeConnection):
    """Really copies files and runs remote commands locally, failing on a non-zero exit."""

    def sendfile(self, src: Any, dst: Any, dryrun: bool = False) -> None:
        super().sendfile(src, dst)
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        Path(dst).write_bytes(Path(src).read_bytes())

    def getfile(self, src: Any, dst: Any, dryrun: bool = False) -> None:
        super().getfile(src, dst)
        Path(dst).write_bytes(Path(src).read_bytes())

    def execute(self, command: Any, stdout: Any = None, stderr: Any = None, dryrun: bool = False) -> FakeProc:
        proc = super().execute(command, stdout, stderr, dryrun)
        argv = [str(c) for c in command]
        if argv[:2] == ["bash", "-c"]:
            subprocess.run(["bash", "-c", argv[2]], check=True)
        else:
            subprocess.run(argv, check=True)
        return proc


class ShellConnection(FakeConnection):
    """Runs remote commands locally and reports the exit code instead of raising."""

    def execute(self, command: Any, stdout: Any = None, stderr: Any = None, dryrun: bool = False) -> FakeProc:
        argv = [str(c) for c in command]
        self.executed.append(argv)
        proc = subprocess.run(["bash", "-c", argv[2]] if argv[:2] == ["bash", "-c"] else argv)
        return FakeProc(returncode=proc.returncode)


class StderrShellConnection(FakeConnection):
    """Runs remote commands locally and hands back their stderr."""

    def execute(self, command: Any, stdout: Any = None, stderr: Any = None, dryrun: bool = False) -> FakeProc:
        proc = subprocess.run([str(c) for c in command], capture_output=True)
        return FakeProc(returncode=proc.returncode, stderr=proc.stderr)


class LockConnection(FakeConnection):
    """The lock `mkdir` fails `busy_for` times, then succeeds."""

    def __init__(self, busy_for: int) -> None:
        super().__init__()
        self.busy_for = busy_for
        self.attempts = 0

    def execute(self, command: Any, stdout: Any = None, stderr: Any = None, dryrun: bool = False) -> FakeProc:
        argv = [str(c) for c in command]
        self.executed.append(argv)
        if argv[:2] == ["bash", "-c"] and "mkdir" in argv[2] and transfer.SHIP_LOCK_SUFFIX in argv[2]:
            self.attempts += 1
            if self.attempts <= self.busy_for:
                return FakeProc(returncode=1)
        return FakeProc()


def _write_zstd_tar(archive: Path, tree: Path) -> None:
    """Stand in for the job's final step: a .tar.zst of `tree`."""
    plain = archive.with_suffix(".plain.tar")
    with tarfile.open(plain, "w") as tar:
        tar.add(tree, arcname=".")
    subprocess.run(["zstd", "-q", "-f", str(plain), "-o", str(archive)], check=True)
    plain.unlink()


def _make_tree(root: Path, name: str, body: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(body)
    return root


def test_ship_source_sends_the_deps_in_one_archive_the_job_unpacks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = _make_tree(tmp_path / "checkout", "file.txt", "hello")
    dep0 = _make_tree(tmp_path / "dep0", "libfoo.so.1", "x")
    (dep0 / "libfoo.so").symlink_to("libfoo.so.1")
    dep1 = _make_tree(tmp_path / "dep1", "libbar.a", "y")
    staging = tmp_path / "remote" / "staging" / "art"
    conn = CopyingConnection()

    transfer.ship_source(
        conn,
        local_source_dir=str(src),
        staging_dir=str(staging),
        run_id="42-1",
        tar_dir=str(tmp_path / "stage"),
        local_prefixes=[str(dep0), str(dep1)],
    )

    assert [dst for _, dst in conn.sent] == [str(staging / "source.tar.zst"), str(staging / "deps.tar.zst")]
    assert (staging / "TRANSFER_COMPLETED").is_file()
    assert not any((tmp_path / "stage").iterdir())
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("ship: source (1 files, ")
    assert out[1].startswith("ship: 2 deps (3 files, ") and "send" in out[1]
    assert out[2].startswith("ship: done in ")

    # As the job does it, after the marker.
    deps_dir = tmp_path / "node" / "ci-deps-42-1"
    block = "\n".join(jobscript._marker_wait_block(str(staging), "42-1", 5, deps=True))
    subprocess.run(
        ["bash", "-euc", block],
        check=True,
        env={**os.environ, "TMPDIR": str(tmp_path / "node"), "CI_DEPS_DIR": str(deps_dir)},
    )
    assert (deps_dir / "dep0" / "libfoo.so.1").read_text() == "x"
    assert os.readlink(deps_dir / "dep0" / "libfoo.so") == "libfoo.so.1"
    assert (deps_dir / "dep1" / "libbar.a").read_text() == "y"


def test_ship_source_raises_on_remote_failure(tmp_path: Path) -> None:
    src = _make_tree(tmp_path / "checkout", "file.txt", "hello")
    conn = FakeConnection(exec_returncode=1, exec_stderr=b"permission denied")
    with pytest.raises(CIError, match="Staging reset failed.*permission denied"):
        transfer.ship_source(
            conn,
            local_source_dir=str(src),
            staging_dir="/remote/staging/art",
            run_id="42-1",
            tar_dir=str(tmp_path / "stage"),
        )


def test_ship_source_reset_clears_prepopulated_staging(tmp_path: Path) -> None:
    src = _make_tree(tmp_path / "checkout", "file.txt", "hello")
    staging = tmp_path / "remote" / "staging" / "art"
    (staging / "deps" / "0").mkdir(parents=True)
    (staging / "deps" / "0" / "wheel.whl").write_text("stale")
    (staging / "TRANSFER_COMPLETED_00-0").write_text("")

    transfer.ship_source(
        CopyingConnection(),
        local_source_dir=str(src),
        staging_dir=str(staging),
        run_id="42-1",
        tar_dir=str(tmp_path / "stage"),
    )

    assert not (staging / "TRANSFER_COMPLETED_00-0").exists()
    assert not (staging / "deps").exists()
    assert not (staging.parent / "art.trash.42-1").exists()
    assert (staging / "source.tar.zst").is_file()
    assert (staging / "TRANSFER_COMPLETED").is_file()


def test_ship_source_ships_files_privately_before_the_marker(tmp_path: Path) -> None:
    src = _make_tree(tmp_path / "checkout", "file.txt", "hello")
    tool = _make_tree(tmp_path / "bin", "sccache", "#!/bin/sh\n") / "sccache"
    secret = _make_tree(tmp_path / "env", "sccache.env", "export AWS_SECRET_ACCESS_KEY=x\n") / "sccache.env"
    staging = tmp_path / "remote" / "staging" / "art"
    conn = CopyingConnection()

    transfer.ship_source(
        conn,
        local_source_dir=str(src),
        staging_dir=str(staging),
        run_id="42-1",
        tar_dir=str(tmp_path / "stage"),
        extra_files=[(str(tool), "tools/sccache", 0o755), (str(secret), "sccache.env", 0o600)],
    )

    assert staging.stat().st_mode & 0o777 == 0o700
    assert (staging / "tools" / "sccache").stat().st_mode & 0o777 == 0o755
    assert (staging / "sccache.env").stat().st_mode & 0o777 == 0o600
    assert conn.executed[-1] == ["touch", str(staging / "TRANSFER_COMPLETED")]


def test_truncate_remote_file_empties_a_previous_attempts_output(tmp_path: Path) -> None:
    output = tmp_path / "hpc-jobs" / "art.out"
    output.parent.mkdir(parents=True)
    output.write_text(f"building...\n{jobscript.SENTINEL_FAILURE} 1111\n")
    transfer.truncate_remote_file(CopyingConnection(), path=str(output))
    assert output.read_text() == ""


def test_truncate_remote_file_creates_the_output_and_its_parent(tmp_path: Path) -> None:
    output = tmp_path / "hpc-jobs" / "art.out"
    transfer.truncate_remote_file(CopyingConnection(), path=str(output))
    assert output.is_file()


def test_ship_lock_creates_the_lock_parent_before_claiming(tmp_path: Path) -> None:
    """A first-ever build has no `staging/` yet, and the claim `mkdir` is not `-p`."""
    lock = tmp_path / "work" / "staging" / ("art" + transfer.SHIP_LOCK_SUFFIX)
    with transfer.ship_lock(ShellConnection(), staging_dir=str(tmp_path / "work" / "staging" / "art"), run_id="1-1"):
        assert lock.is_dir()
    assert not lock.exists()


def test_ship_lock_is_exclusive_against_a_second_shipper(tmp_path: Path) -> None:
    staging = tmp_path / "staging" / "art"
    conn = ShellConnection()
    lock_dir = transfer._ship_lock_path(str(staging))
    with transfer.ship_lock(conn, staging_dir=str(staging), run_id="1-1"):
        assert not transfer._try_acquire_lock(conn, lock_dir=lock_dir, run_id="2-1", stale_minutes=30)
    assert transfer._try_acquire_lock(conn, lock_dir=lock_dir, run_id="2-1", stale_minutes=30)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores the read-only parent")
def test_a_lock_that_cannot_be_created_fails_at_once(tmp_path: Path) -> None:
    """Not "locked by another run" for 15 minutes: the filesystem refused, so say why."""
    parent = tmp_path / "locks"
    parent.mkdir()
    parent.chmod(0o500)
    try:
        with pytest.raises(CIError, match="Cannot create the lock .*Permission denied.*No other run holds it"):
            transfer._try_acquire_lock(
                StderrShellConnection(), lock_dir=str(parent / "art"), run_id="1-1", stale_minutes=30
            )
    finally:
        parent.chmod(0o700)


def test_ship_lock_waits_for_the_holder_then_acquires(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    conn = LockConnection(busy_for=2)
    with transfer.ship_lock(conn, staging_dir="/remote/staging/art", run_id="1-1", poll=7):
        pass
    assert conn.attempts == 3
    assert slept == [7, 7]


def test_ship_lock_times_out_rather_than_shipping_anyway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    conn = LockConnection(busy_for=10_000)
    with pytest.raises(CIError, match="waiting for the staging lock"):
        with transfer.ship_lock(conn, staging_dir="/remote/staging/art", run_id="1-1", timeout=0, poll=1):
            raise AssertionError("body must not run without the lock")


def test_ship_lock_releases_when_the_ship_fails(tmp_path: Path) -> None:
    staging = tmp_path / "staging" / "art"
    with pytest.raises(CIError, match="boom"):
        with transfer.ship_lock(ShellConnection(), staging_dir=str(staging), run_id="1-1"):
            raise CIError("boom")
    assert not Path(transfer._ship_lock_path(str(staging))).exists()


def test_dryrun_transfers_nothing_and_writes_no_local_tarball(tmp_path: Path) -> None:
    src = _make_tree(tmp_path / "checkout", "file.txt", "hello")
    stage = str(tmp_path / "stage")
    conn = FakeConnection()
    transfer.ship_source(
        conn, local_source_dir=str(src), staging_dir="/r/staging/art", run_id="1-1", tar_dir=stage, dryrun=True
    )
    with transfer.ship_lock(conn, staging_dir="/r/staging/art", run_id="1-1", dryrun=True):
        pass
    transfer.fetch_tree(conn, remote_dir="/r/ref/art", local_dir=str(tmp_path / "out"), tar_dir=stage, dryrun=True)
    transfer.push_tree(conn, local_dir=str(src), remote_dir="/r/inputs/art", tar_dir=stage, dryrun=True)
    transfer.remove_tree(conn, remote_dir="/r/out/art", dryrun=True)
    assert conn.executed == [] and conn.sent == [] and conn.fetched == []
    assert not (tmp_path / "stage").exists()
    assert not (tmp_path / "out").exists()


def test_push_then_fetch_roundtrip_preserves_tree(tmp_path: Path) -> None:
    src = _make_tree(tmp_path / "inputs", "hello.txt", "content-xyz")
    conn = CopyingConnection()
    remote = tmp_path / "remote" / "inputs" / "art"
    transfer.push_tree(conn, local_dir=str(src), remote_dir=str(remote), tar_dir=str(tmp_path / "stage"))
    assert (remote / "hello.txt").read_text() == "content-xyz"
    assert not any((tmp_path / "stage").iterdir())

    fetched = tmp_path / "back"
    transfer.fetch_tree(conn, remote_dir=str(remote), local_dir=str(fetched), tar_dir=str(tmp_path / "stage2"))
    assert (fetched / "hello.txt").read_text() == "content-xyz"
    assert not any((tmp_path / "stage2").iterdir())

    transfer.remove_tree(conn, remote_dir=str(remote))
    assert not remote.exists()


@pytest.mark.skipif(sys.version_info < (3, 11, 4), reason="tarfile extraction filters (PEP 706)")
def test_push_without_unpack_sends_only_the_tarball(tmp_path: Path) -> None:
    src = _make_tree(tmp_path / "checkout", "hello.txt", "content-xyz")
    remote = tmp_path / "remote" / "checkout" / "art"
    tarball = transfer.push_tree(
        CopyingConnection(), local_dir=str(src), remote_dir=str(remote), tar_dir=str(tmp_path / "stage"), unpack=False
    )
    assert tarball == f"{remote}.push.tar.zst"
    assert not remote.exists()
    unpacked = tmp_path / "unpacked"
    unpacked.mkdir()
    transfer._unzstd_into(Path(tarball), unpacked)
    assert (unpacked / "hello.txt").read_text() == "content-xyz"

    transfer.remove_tree(CopyingConnection(), remote_dir=str(remote))
    assert not Path(tarball).exists()


@pytest.mark.skipif(sys.version_info < (3, 11, 4), reason="tarfile extraction filters (PEP 706)")
def test_ship_then_fetch_roundtrip_preserves_tree(tmp_path: Path) -> None:
    src = _make_tree(tmp_path / "checkout", "hello.txt", "content-xyz")
    conn = CopyingConnection()
    staging = tmp_path / "remote" / "staging" / "art"
    transfer.ship_source(
        conn, local_source_dir=str(src), staging_dir=str(staging), run_id="42-1", tar_dir=str(tmp_path / "stage")
    )
    assert transfer.marker_exists(ShellConnection(), staging_dir=str(staging))
    assert not transfer.marker_exists(ShellConnection(), staging_dir=str(tmp_path))
    assert not any((tmp_path / "stage").iterdir())
    unpacked = tmp_path / "unpacked"
    unpacked.mkdir()
    transfer._unzstd_into(staging / "source.tar.zst", unpacked)
    assert (unpacked / "hello.txt").read_text() == "content-xyz"

    _write_zstd_tar(Path(jobscript.install_archive_path(str(unpacked))), unpacked)
    fetched = tmp_path / "back"
    transfer.fetch_install(
        conn, remote_install_dir=str(unpacked), local_install_dir=str(fetched), tar_dir=str(tmp_path / "stage2")
    )
    assert (fetched / "hello.txt").read_text() == "content-xyz"
    assert not any((tmp_path / "stage2").iterdir())


def test_fetch_install_fails_when_the_job_wrote_no_archive(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        transfer.fetch_install(
            CopyingConnection(),
            remote_install_dir=str(tmp_path / "never-archived"),
            local_install_dir=str(tmp_path / "back"),
            tar_dir=str(tmp_path / "stage"),
        )


# Kept in step with ecmwf/build-package-hpc's config.yml.
BATCH_SITES: Final = ["hpc-batch", "aa-batch", "ab-batch", "ac-batch", "ad-batch", "ag-batch", "lumi"]
DIRECT_SITES: Final = ["hpc-login", "lumi-login", "local-direct"]


@pytest.mark.parametrize("site_name", BATCH_SITES)
def test_packaged_config_provides_batch_site(site_name: str) -> None:
    ensure_batch_site(load_site(site_name), site_name)


@pytest.mark.parametrize("site_name", DIRECT_SITES)
def test_packaged_config_rejects_direct_site_for_builds(site_name: str) -> None:
    with pytest.raises(CIError):
        ensure_batch_site(load_site(site_name), site_name)


def test_packaged_config_rejects_an_unknown_site() -> None:
    with pytest.raises(Exception, match="Unknown site"):
        load_site("no-such-cluster")
