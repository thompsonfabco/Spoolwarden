"""The restore drill and the test harness never leave a throwaway PostgreSQL cluster behind.

A drill that fails, raises or is interrupted after its cluster started stops that cluster (pg_ctl on its own data
dir) and removes its own folder by exact path. `pg_ctl start` runs with no pipes: the server it leaves running
inherits pg_ctl's handles, so reading them would wait for an end of file that never comes. The harness cluster
(sw_pg.PgCluster) is held to the same: a start that fails reports the server log, and a stop leaves no server."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import sw_pg
import pytest

from spoolwarden.enterprise.store import drill, restore
from spoolwarden.enterprise.store.errors import StoreError


# ---------------------------------------------------------------- no pipes for the start (any platform)

def test_pg_ctl_start_runs_with_no_pipes(tmp_path, monkeypatch):
    """The start is run with stdout and stderr to DEVNULL and close_fds; the other tools keep their output."""
    seen: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kw):
        seen.append((list(cmd), kw))
        return subprocess.CompletedProcess(cmd, 0, stdout="" if kw.get("text") else None, stderr="")

    monkeypatch.setattr(drill.subprocess, "run", fake_run)
    monkeypatch.setattr(drill, "_postgres_uid_gid", lambda: None)
    monkeypatch.setattr(restore, "find_pg_binary", lambda tool, **_k: Path(tool))
    drill._bootstrap_throwaway_cluster(tmp_path / "d")
    starts = [kw for cmd, kw in seen if "start" in cmd]
    assert len(starts) == 1, seen
    kw = starts[0]
    assert kw["stdout"] is subprocess.DEVNULL and kw["stderr"] is subprocess.DEVNULL, kw
    assert kw["stdin"] is subprocess.DEVNULL and kw["close_fds"] is True, kw
    assert "capture_output" not in kw, kw
    others = [kw for cmd, kw in seen if "start" not in cmd]
    assert others and all(kw.get("capture_output") for kw in others), others


def test_a_failed_bootstrap_after_the_start_stops_its_own_cluster(tmp_path, monkeypatch):
    """The bootstrap fails after pg_ctl start: pg_ctl stop runs on that data dir and nothing else."""
    seen: list[list[str]] = []
    pgdata = tmp_path / "d" / "pgdata"

    def fake_run(cmd, **kw):
        seen.append(list(cmd))
        if "start" in cmd:
            (pgdata / "postmaster.pid").write_text("4242\n", encoding="utf-8")
        if "stop" in cmd:
            (pgdata / "postmaster.pid").unlink()
        rc = 3 if any("psql" in part for part in cmd) else 0
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="bootstrap failed")

    monkeypatch.setattr(drill.subprocess, "run", fake_run)
    monkeypatch.setattr(drill, "_postgres_uid_gid", lambda: None)
    monkeypatch.setattr(restore, "find_pg_binary", lambda tool, **_k: Path(tool))
    with pytest.raises(StoreError, match="bootstrap"):
        drill._bootstrap_throwaway_cluster(tmp_path / "d")
    stops = [cmd for cmd in seen if "stop" in cmd]
    assert len(stops) == 1, seen
    assert stops[0][stops[0].index("-D") + 1] == str(pgdata), stops
    assert "immediate" in stops[0], stops


# ---------------------------------------------------------------- with real PostgreSQL binaries

def _pg_bin() -> Path:
    try:
        found = sw_pg.find_pg_bin()
    except RuntimeError as exc:
        pytest.fail(str(exc))
    if found is None:
        pytest.skip(sw_pg.WINDOWS_SKIP_REASON)
    bin_dir, _major = found
    if sys.platform.startswith("win"):
        sw_pg._ensure_win_pg_dlls(bin_dir)
    return bin_dir


def _alive(pid: int) -> bool:
    if sys.platform.startswith("win"):
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259                              # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _gone(pid: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.2)
    return not _alive(pid)


def _postmaster_pid(pgdata: Path) -> int:
    return int((pgdata / "postmaster.pid").read_text(encoding="utf-8").splitlines()[0])


@pytest.fixture
def drill_env(tmp_path, monkeypatch):
    """A drill folder base the cluster's user can enter, the harness's binaries, and nothing reaching a live store."""
    bin_dir = _pg_bin()
    if sys.platform.startswith("win"):
        base = sw_pg.pg_data_root("drill", tmp_path)
    else:
        base = Path(tempfile.mkdtemp(prefix="fkdrill-"))
        os.chmod(base, 0o711)
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("SPOOLWARDEN_PG_BIN", str(bin_dir))
    monkeypatch.setenv("SPOOLWARDEN_DRILL_TMP", str(base))
    dump = tmp_path / "given.dump"
    dump.write_bytes(b"not read: restore.run is replaced")
    restore.manifest_sidecar_path(dump).write_bytes(b"<x/>")
    monkeypatch.setattr(restore, "default_live_conninfo", lambda role_key="backup": "host=live.invalid")
    monkeypatch.setattr(restore, "read_dump_manifest", lambda path: object())
    monkeypatch.setattr(restore, "record_drill_event", lambda **_k: None)
    yield base, dump
    shutil.rmtree(base, ignore_errors=True)


def _fail_after_start(monkeypatch, exc: BaseException) -> dict:
    """restore.run, replaced: notes the running cluster (its data dir and postmaster pid), then raises `exc`."""
    seen: dict = {}

    def fake_run(dump_path, *, target_conninfo, marker_path, **_k):
        pgdata = Path(marker_path).parent / "pgdata"
        seen["drill_dir"] = Path(marker_path).parent
        seen["pgdata"] = pgdata
        seen["pid"] = _postmaster_pid(pgdata)
        assert _alive(seen["pid"]), "the throwaway cluster runs while the drill restores into it"
        raise exc

    monkeypatch.setattr(restore, "run", fake_run)
    return seen


def test_a_drill_that_fails_after_the_start_leaves_no_cluster_and_no_folder(drill_env, monkeypatch):
    base, dump = drill_env
    seen = _fail_after_start(monkeypatch, StoreError("forced failure after the start"))
    result = drill.run_drill(dump_path=dump)
    assert result.ok is False and "forced failure" in result.reason, result
    assert seen.get("pid"), "the drill never reached its restore"
    assert _gone(seen["pid"]), f"postgres {seen['pid']} for {seen['pgdata']} still runs"
    assert not seen["drill_dir"].exists(), f"{seen['drill_dir']} was left behind"
    assert not [p for p in base.iterdir() if p.name.startswith("spoolwarden-drill-")], list(base.iterdir())


def test_an_interrupted_drill_leaves_no_cluster_and_no_folder(drill_env, monkeypatch):
    _base, dump = drill_env
    seen = _fail_after_start(monkeypatch, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        drill.run_drill(dump_path=dump)
    assert seen.get("pid"), "the drill never reached its restore"
    assert _gone(seen["pid"]), f"postgres {seen['pid']} for {seen['pgdata']} still runs"
    assert not seen["drill_dir"].exists(), f"{seen['drill_dir']} was left behind"


def test_a_failed_bootstrap_with_real_binaries_leaves_no_cluster(drill_env, monkeypatch):
    """The server starts, the bootstrap fails: the drill's own cluster is stopped and its folder removed."""
    base, dump = drill_env
    real = drill._run_pg_cmd
    pids: list[int] = []

    def failing_bootstrap(argv, *, label, **kw):
        if label == "bootstrap":
            pgdata = next(base.glob("spoolwarden-drill-*")) / "pgdata"
            pids.append(_postmaster_pid(pgdata))
            raise StoreError("drill bootstrap forced to fail")
        return real(argv, label=label, **kw)

    monkeypatch.setattr(drill, "_run_pg_cmd", failing_bootstrap)
    result = drill.run_drill(dump_path=dump)
    assert result.ok is False and "bootstrap" in result.reason, result
    assert pids and _gone(pids[0]), f"postgres {pids} still runs"
    assert not [p for p in base.iterdir() if p.name.startswith("spoolwarden-drill-")], list(base.iterdir())


def _long_drill_base(base: Path) -> Path:
    """A folder below `base` so long that `<it>/spoolwarden-drill-<id>/sock/.s.PGSQL.5432` passes the socket limit."""
    pad = max(1, 120 - len(os.fsencode(str(base))))
    long_base = base / ("p" * min(pad, 200))
    long_base.mkdir(mode=0o711)
    os.chmod(long_base, 0o711)
    return long_base


@pytest.mark.skipif(sys.platform.startswith("win"), reason="Windows drills listen on 127.0.0.1, not a socket folder")
def test_a_drill_below_a_long_folder_starts_and_leaves_no_socket_folder(drill_env, monkeypatch):
    """A long SPOOLWARDEN_DRILL_TMP: the cluster still starts (its socket goes to a short private folder) and the drill
    removes that folder as well as its own."""
    base, dump = drill_env
    long_base = _long_drill_base(base)
    monkeypatch.setenv("SPOOLWARDEN_DRILL_TMP", str(long_base))
    made: list[Path] = []
    real_make = drill._make_socket_dir

    def recording_make(drill_dir):
        assert not drill._socket_file_fits(drill_dir / "sock"), "the drill folder's own socket path must be too long"
        made.append(real_make(drill_dir))
        return made[-1]

    monkeypatch.setattr(drill, "_make_socket_dir", recording_make)
    seen = _fail_after_start(monkeypatch, StoreError("forced failure after the start"))
    result = drill.run_drill(dump_path=dump)
    assert result.ok is False and "forced failure" in result.reason, result
    assert seen.get("pid"), f"the drill cluster never started: {result.reason}"
    assert made and made[0].parent != seen["drill_dir"] and drill._socket_file_fits(made[0]), made
    assert _gone(seen["pid"]), f"postgres {seen['pid']} for {seen['pgdata']} still runs"
    assert not seen["drill_dir"].exists(), f"{seen['drill_dir']} was left behind"
    assert not made[0].exists(), f"the socket folder {made[0]} was left behind"


@pytest.mark.skipif(sys.platform.startswith("win"), reason="Windows drills use no socket folder")
def test_the_socket_folder_is_the_drill_folders_own_when_its_path_fits(tmp_path, monkeypatch):
    base = Path(tempfile.mkdtemp(prefix="fkdrill-"))
    try:
        own = drill._make_socket_dir(base / "d")
        assert own == base / "d" / "sock" and own.is_dir()
    finally:
        shutil.rmtree(base, ignore_errors=True)


@pytest.mark.skipif(sys.platform.startswith("win"), reason="Windows drills use no socket folder")
def test_a_too_long_socket_path_with_no_short_root_fails_with_a_clear_reason(tmp_path, monkeypatch):
    long_dir = tmp_path / ("q" * 120) / "d"
    monkeypatch.setattr(drill, "_SHORT_SOCKET_ROOTS", (tmp_path / ("r" * 120),))
    with pytest.raises(StoreError, match="Unix socket limit"):
        drill._make_socket_dir(long_dir)
    assert not (long_dir / "sock").exists()


# ---------------------------------------------------------------- the harness cluster

def _harness_cluster(tmp_path: Path, *, bad_conf: bool = False) -> tuple[sw_pg.PgCluster, Path]:
    bin_dir = _pg_bin()
    is_windows = sys.platform.startswith("win")
    root = sw_pg.pg_data_root("leak", tmp_path) if is_windows else Path(tempfile.mkdtemp(prefix="fkpg-leak-"))
    run_as = "postgres" if (not is_windows and hasattr(os, "geteuid") and os.geteuid() == 0) else None
    if run_as:
        sw_pg._chown_postgres(root)
    data_dir = root / "pgdata"
    subprocess_args = [str(sw_pg._exe(bin_dir, "initdb")), "-D", str(data_dir), "-U", "postgres", "--auth=trust",
                       "--no-sync", "-E", "UTF8", "--locale=C"]
    sw_pg._run_pg_cmd(subprocess_args, run_as=run_as, timeout=60, check=True)
    listen = "127.0.0.1" if is_windows else ""
    with (data_dir / "postgresql.conf").open("a", encoding="utf-8") as fh:
        fh.write(f"\nlisten_addresses = '{listen}'\n")
        if not is_windows:
            fh.write(f"unix_socket_directories = '{root}'\n")
        if bad_conf:
            fh.write("no_such_setting_here = 1\n")          # postgres refuses to start on an unknown setting
    cluster = sw_pg.PgCluster(socket_dir=root, port=sw_pg._free_port(), bin_dir=bin_dir, major=0,
                              log_path=root / "postgres.log", data_dir=data_dir,
                              host="127.0.0.1" if is_windows else "", run_as=run_as)
    return cluster, root


def test_the_harness_cluster_stop_leaves_no_server(tmp_path):
    cluster, root = _harness_cluster(tmp_path)
    try:
        cluster.start(timeout=30)
        pid = _postmaster_pid(cluster.data_dir)
        assert _alive(pid)
        cluster.stop(mode="immediate", timeout=10)
        assert _gone(pid), f"harness postgres {pid} still runs after stop"
        assert not cluster.is_running()
    finally:
        cluster.stop(mode="immediate", timeout=10)
        shutil.rmtree(root, ignore_errors=True)
    assert not root.exists()


def test_a_harness_start_that_fails_reports_the_log_and_leaves_no_server(tmp_path):
    """A start the server refuses (an unknown setting) returns at once (no wait on pipes), names the setting from the
    server log, and leaves no server and, after the cleanup, no folder."""
    cluster, root = _harness_cluster(tmp_path, bad_conf=True)
    try:
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="no_such_setting_here"):
            cluster.start(timeout=15)
        assert time.monotonic() - started < 60, "the failed start waited on its pipes"
        assert not cluster.is_running()
        assert not (cluster.data_dir / "postmaster.pid").exists()
    finally:
        cluster.stop(mode="immediate", timeout=10)
        shutil.rmtree(root, ignore_errors=True)
    assert not root.exists()


def test_a_harness_start_on_a_taken_port_starts_again_on_a_fresh_one(tmp_path):
    """The port the harness picked is taken before postgres binds it: the start is tried again on a fresh port, with a
    warning that names the taken one, and the cluster it returns runs on the new port."""
    cluster, root = _harness_cluster(tmp_path)
    conf = cluster.data_dir / "postgresql.conf"
    with conf.open("a", encoding="utf-8") as fh:
        fh.write("listen_addresses = '127.0.0.1'\n")       # on Linux too: the race is a TCP bind
    started = cluster
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen(1)
            port = taken.getsockname()[1]
            cluster = replace(cluster, port=port)
            with pytest.warns(UserWarning, match=f"could not bind port {port} "):
                started = sw_pg._start_on_a_free_port(cluster, conf, timeout=15)
        assert started.port != port and started.is_running()
        assert conf.read_text(encoding="utf-8").rstrip().endswith(f"port = {started.port}")
    finally:
        started.stop(mode="immediate", timeout=10)
        cluster.stop(mode="immediate", timeout=10)
        shutil.rmtree(root, ignore_errors=True)
    assert not root.exists()


def test_a_harness_start_that_fails_for_another_reason_is_not_tried_again(tmp_path):
    """Only a bind failure is tried on a fresh port: an unknown setting fails the first start, with no retry."""
    cluster, root = _harness_cluster(tmp_path, bad_conf=True)
    conf = cluster.data_dir / "postgresql.conf"
    before = conf.read_text(encoding="utf-8")
    try:
        with pytest.raises(RuntimeError, match="no_such_setting_here"):
            sw_pg._start_on_a_free_port(cluster, conf, timeout=15)
        assert conf.read_text(encoding="utf-8") == before        # no fresh port was written
    finally:
        cluster.stop(mode="immediate", timeout=10)
        shutil.rmtree(root, ignore_errors=True)
    assert not root.exists()
