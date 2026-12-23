"""A database that is stopped, accepts and never answers, or is frozen (D589), against a real cluster.

Run explicitly, as the other T02 cases: `python -m pytest server/tests/at02/outage_cases.py`, with AT02_RIG_DIR set."""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from spoolwarden import config, datastore_mode as dm, event_sink, modules, pairing, status, watch
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import audit_spool

from .endpoint_cases import _root_env
from .pg_fixture import _product_cluster, authority, bind, load_rig, pin_etc, point_at

pytestmark = [pytest.mark.datastore_record,  # these cases replace the mode record
              pytest.mark.skipif(sys.platform != "linux", reason="Linux services")]

STATUS_LIMIT = 15.0  # seconds `status` may take against a database that hangs (D589 3)


class _Hub:
    """One Hub on a real cluster, with ways to take its database away and give it back."""

    def __init__(self, rig, bins, data, sock, port, record, root):
        self.rig, self.bins, self.data, self.sock, self.port = rig, bins, data, sock, port  # the running cluster
        self.record, self.root = record, root  # the database mode record; the test's folder
        self.frozen: list[int] = []  # processes stopped by freeze()
        self.holes: list = []  # listeners of hole(), with what they accepted

    def stop(self):
        self.rig._stop_cluster(self.bins["pg_ctl"], self.data, mode="fast")

    def start(self):
        self.rig._start_cluster(self.bins["pg_ctl"], self.data, self.sock, self.port)

    def freeze(self):
        """Stop the postmaster and every process under it: the port accepts, nothing answers."""
        master = int((self.data / "postmaster.pid").read_text().split()[0])
        os.kill(master, signal.SIGSTOP)
        self.frozen.append(master)
        for stat in Path("/proc").glob("[0-9]*/stat"):
            try:
                if int(stat.read_text().rsplit(")", 1)[1].split()[1]) == master:
                    os.kill(int(stat.parent.name), signal.SIGSTOP)
                    self.frozen.append(int(stat.parent.name))
            except (OSError, ValueError):
                continue

    def thaw(self):
        for pid in reversed(self.frozen):
            os.kill(pid, signal.SIGCONT)
        self.frozen.clear()

    def hole(self):
        """Point the Hub at a port that accepts and never says anything."""
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(200)
        accepted: list = []  # kept open until the end of the test

        def accept():
            while True:
                try:
                    accepted.append(listener.accept()[0])
                except OSError:
                    return
        threading.Thread(target=accept, daemon=True).start()
        self.holes.append((listener, accepted))
        point_at(self.root, listener.getsockname()[1])

    def hang(self, how):
        if how == "frozen":
            self.freeze()
        else:
            self.hole()

    def events(self) -> Counter:
        """Every event the database holds, by kind, once the spool has been written to it."""
        list(audit_spool.drain(source="service"))
        with psycopg.connect(host="127.0.0.1", port=self.port, dbname="spoolwarden", user="postgres") as conn:
            return Counter(dict(conn.execute("SELECT kind, count(*) FROM audit.event GROUP BY kind").fetchall()))


@pytest.fixture
def hub(tmp_path, monkeypatch):
    rig = load_rig()
    bins = rig._pg_bins()
    stage, owner = tmp_path / "stage", uuid4().hex
    rig._init_stage_marker(stage, owner)
    made = None
    try:
        with authority(tmp_path, monkeypatch):
            pin_etc(tmp_path, monkeypatch, "outage-etc").parent.mkdir(parents=True, exist_ok=True)
            for key in ("STATE", "WEB_STATE", "OPT", "BACKUPS", "SETUP_RUN"):
                (tmp_path / key.lower()).mkdir(exist_ok=True)
                for prefix in ("SPOOLWARDEN_", "FK_"):
                    monkeypatch.setenv(prefix + key, str(tmp_path / key.lower()))
            (tmp_path / "inventory").mkdir()
            for prefix in ("SPOOLWARDEN_", "FK_"):
                monkeypatch.setenv(prefix + "SETUP_SOCKET", str(tmp_path / "unused.sock"))
                monkeypatch.setenv(prefix + "NO_SYSTEMD", "1")
                monkeypatch.setenv(prefix + "NATIVE_INVENTORY_DB", str(tmp_path / "inventory" / "inventory.db"))
            pairing.make_cert("localhost", [], config.paths().etc)
            cfg = {"modules": {"server": True, "printers": True, "enterprise": True, "web": True},
                   "server_name": "Shop", "web": {"public_url": "https://localhost", "lan": ["127.0.0.0/8"]}}
            modules.native_settings(cfg)
            data, sock, port = _product_cluster(rig, bins, stage / "p")
            with psycopg.connect(host="127.0.0.1", port=port, dbname="spoolwarden", user="postgres") as conn:
                system = conn.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()[0]
                conn.execute("INSERT INTO sw_meta.datastore_singleton(cutover_id, generation, epoch) "
                             "VALUES ('cutover-rig-001', 1, 3)")
            record = bind({"database": "spoolwarden", "system_identifier": system, "cutover_id": "cutover-rig-001",
                           "generation": 1}, 3)
            from spoolwarden.apply.executor import _ensure_service_spool_parent
            _ensure_service_spool_parent()
            point_at(tmp_path, port)
            store.reset_for_tests()
            config.save(cfg)
            config.load_for_start()  # keeps the start copy, as a running Hub has
            made = _Hub(rig, bins, data, sock, port, record, tmp_path)
            try:
                yield made
            finally:
                made.thaw()
                for listener, accepted in made.holes:
                    listener.close()
                    for one in accepted:
                        one.close()
                store.reset_for_tests()
    finally:
        rig.teardown_stage(stage, owner=owner)


def _loop(rows=status.collect):
    sink = event_sink.StoreSink()
    return watch.Loop(sink, rows=rows, devices=lambda: [])


def _raised(loop) -> set:
    return {e["condition"]["key"] for e in loop.sink.conditions()}


def test_an_outage_is_one_event_at_each_end(hub):
    loop = _loop()
    loop.tick()
    loop.tick()
    raised, before = _raised(loop), hub.events()
    assert any(key.startswith("check:") for key in raised)
    hub.stop()
    for _ in range(3):
        loop.tick()
    assert len(list(audit_spool.spool_dir("service").glob("2*.xml"))) == 1
    hub.start()
    loop.tick()
    assert hub.events() - before == Counter({"enterprise.db_state": 2})
    assert _raised(loop) == raised


@pytest.mark.parametrize("when", ["back_before_the_comparison", "gone_before_the_comparison"])
def test_a_database_that_changes_in_mid_round_changes_no_alert(hub, when, monkeypatch):
    # without the background drain, so what the round itself writes does not depend on which thread is first
    monkeypatch.setattr(audit_spool, "after_service_write", lambda: None)
    change: list = []  # "now" once the next read of the rows is to move the database

    def rows():
        if not change:
            return status.collect()
        if when.startswith("back"):
            hub.stop()
            out = status.collect()
            hub.start()
        else:
            out = status.collect()
            hub.stop()
        return out
    loop = _loop(rows)
    loop.tick()
    loop.tick()
    raised, before = _raised(loop), hub.events()
    change.append("now")
    loop.tick()
    change.clear()
    if when.startswith("gone"):
        hub.start()
    loop.tick()
    assert hub.events() - before == Counter({"enterprise.db_state": 2})
    assert _raised(loop) == raised


@pytest.mark.parametrize("how", ["hole", "frozen"])
def test_the_watcher_round_ends_and_writes_one_event(hub, how):
    loop = _loop()
    loop.tick()
    loop.tick()  # the pool is open and warm
    raised, before = _raised(loop), hub.events()
    hub.hang(how)
    for round_ in (1, 2):
        began = time.monotonic()
        loop.tick()
        took = time.monotonic() - began
        print(f"MEASURED watcher round {round_} {how}: {took:.1f} s")
        assert took < STATUS_LIMIT
    hub.thaw()
    point_at(hub.root, hub.port)
    loop.tick()
    assert hub.events() - before == Counter({"enterprise.db_state": 2})
    assert _raised(loop) == raised


def _cli(*args):
    script = "import sys; from spoolwarden import cli; sys.exit(cli.main(sys.argv[1:]))"
    began = time.monotonic()
    done = subprocess.run(["unshare", "--user", "--map-root-user", sys.executable, "-c", script, *args],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, env=_root_env(), timeout=170)
    assert "Traceback" not in done.stderr, done.stderr
    return done.stdout + done.stderr, done.stdout, time.monotonic() - began


@pytest.mark.parametrize("how", ["stopped", "hole", "frozen"])
def test_status_and_report_end_in_time(hub, how, tmp_path):
    store.reset_for_tests()
    hub.stop() if how == "stopped" else hub.hang(how)
    text, _, took = _cli("status")
    print(f"MEASURED status {how}: {took:.1f} s")
    assert took < STATUS_LIMIT and "Shop" in text and "database mode: ENTERPRISE_PG" in text
    assert "alerts.xml" not in text
    _, out, took = _cli("--json", "status")
    print(f"MEASURED status --json {how}: {took:.1f} s")
    assert took < STATUS_LIMIT
    rows = {row["key"]: row for row in json.loads(out)["rows"]}
    assert "database" in rows["hub.alerts-settings"]["text"].lower()
    assert "alerts.xml" not in json.dumps(rows["hub.alerts-settings"])
    target = tmp_path / "report.txt"
    _, _, took = _cli("report", "--out", str(target))
    print(f"MEASURED report {how}: {took:.1f} s")
    assert took < 2 * STATUS_LIMIT
    assert "## Features on\ncould not be read" in target.read_text(encoding="utf-8")


@pytest.mark.parametrize("mode", [dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_status_names_the_mode_it_refuses_in(hub, mode):
    import dataclasses
    hub.stop()
    changed = (dataclasses.replace(hub.record, mode=mode, earlier_mode=dm.LEGACY_SPLIT) if mode == dm.MIGRATING
               else dataclasses.replace(hub.record, mode=mode, reason="cutover_row"))
    with dm.record_lock():
        dm.write_record(changed)
    dm.forget_cache()
    text, _, _ = _cli("status")
    assert f"database mode: {mode}" in " ".join(text.split())  # the terminal wraps the line
