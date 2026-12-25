"""A database that is stopped, accepts and never answers, or is frozen (D589), against a real cluster.

Run explicitly, as the other T02 cases: `python -m pytest server/tests/at02/outage_cases.py`, with AT02_RIG_DIR set."""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from spoolwarden import alerts_api, config, database_ask, datastore_mode as dm, event_sink, modules, pairing, report, status, watch
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import audit_spool, conninfo, pool
from spoolwarden.envnames import new_name
from spoolwarden.enterprise.store.errors import StoreBusy, StoreUnavailable
from spoolwarden.enterprise.store.health import probes

from .endpoint_cases import _root_env
from .pg_fixture import _product_cluster, authority, bind, load_rig, pin_etc, point_at

pytestmark = [pytest.mark.datastore_record,  # these cases replace the mode record
              pytest.mark.skipif(sys.platform != "linux", reason="Linux services")]

STATUS_LIMIT = 15.0  # seconds `status` may take against a database that hangs (D589 3)


def _database_words(said):
    """Without the inventory service's own row: the rig runs none, and that row rightly says so."""
    return [one for one in said if not one.startswith("inventory service")]


class _Hub:
    """One Hub on a real cluster, with ways to take its database away and give it back."""

    def __init__(self, rig, bins, data, sock, port, record, root):
        self.rig, self.bins, self.data, self.sock, self.port = rig, bins, data, sock, port  # the running cluster
        self.record, self.root = record, root  # the database mode record; the test's folder
        self.frozen: list[int] = []  # processes stopped by freeze()
        self.holes: list = []  # listeners of hole(), with what they accepted

    def stop(self):
        self.rig._stop_cluster(self.bins["pg_ctl"], self.data, mode="fast")
        self.silent()

    def silent(self):
        """As if HEARD_WITHIN seconds had passed since the server's last answer."""
        database_ask._HEARD.clear()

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
        self.silent()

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
        self.silent()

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
                monkeypatch.setenv("SPOOLWARDEN_" + key, str(tmp_path / key.lower()))
            for old in ("FK_STATE", "FK_WEB_STATE", "FK_OPT", "FK_BACKUPS", "FK_SETUP_RUN"):  # older names, still read
                monkeypatch.setenv(old, str(tmp_path / old.removeprefix("FK_").lower()))
            (tmp_path / "inventory").mkdir()
            for old, value in (("FK_SETUP_SOCKET", tmp_path / "unused.sock"), ("FK_NO_SYSTEMD", "1"),
                               ("FK_NATIVE_INVENTORY_DB", tmp_path / "inventory" / "inventory.db")):
                for name in (old, new_name(old)):
                    monkeypatch.setenv(name, str(value))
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
    assert watch._outage_mark().exists() and not list(audit_spool.spool_dir("service").glob("2*.xml"))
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
    if how == "hole":   # the pool's connections go to the real server still; a black hole takes those too
        store.reset_for_tests()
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
    assert took < STATUS_LIMIT and "Shop" in text and "database mode: PostgreSQL" in text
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
    hub.stop()
    changed = (dataclasses.replace(hub.record, mode=mode, earlier_mode=dm.LEGACY_SPLIT) if mode == dm.MIGRATING
               else dataclasses.replace(hub.record, mode=mode, reason="cutover_row"))
    with dm.record_lock():
        dm.write_record(changed)
    dm.forget_cache()
    text, _, _ = _cli("status")
    assert f"database mode: {mode}" in " ".join(text.split())  # the terminal wraps the line


class _Running:
    """The loop in its own thread, as in the Hub, counting its rounds. The count is taken at a step that compares
    nothing, so it runs in an outage too."""

    def __init__(self):
        self.rounds = 0  # rounds that reached the production health step
        self.loop = _loop()
        self.loop.production_health = self.count
        self.loop.first = self.loop.every = 0.2
        self.loop.start()

    def count(self):
        self.rounds += 1

    def more(self, count=3):
        wanted = self.rounds + count
        until = time.monotonic() + 90
        while self.rounds < wanted:
            assert self.loop._thread.is_alive(), "the watcher's thread ended"
            assert time.monotonic() < until, "the watcher makes no rounds"
            time.sleep(0.1)


def _write_record(record):
    with dm.record_lock():
        dm.write_record(record)
    dm.forget_cache()


@pytest.mark.parametrize("change", ["identity", "older_copy", "recovery_required", "migrating"])
def test_a_refused_outage_event_does_not_end_the_watcher(hub, change):
    changed = {"identity": dict(system_identifier="1"), "older_copy": dict(epoch=hub.record.epoch + 5),
               "recovery_required": dict(mode=dm.RECOVERY_REQUIRED, reason="cutover_row"),
               "migrating": dict(mode=dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT)}[change]
    before = hub.events()
    running = _Running()
    try:
        running.more()
        hub.stop()
        running.more()
        _write_record(dataclasses.replace(hub.record, **changed))
        running.more()
        hub.start()
        running.more()
        _write_record(hub.record)
        running.more()
    finally:
        running.loop.stop()
    assert (hub.events() - before)["enterprise.db_state"] == 2


@pytest.mark.parametrize("how", ["stopped", "frozen"])
def test_legacy_split_asks_before_the_round(hub, how):
    cfg = config.load()
    _write_record(dm.Record(mode=dm.LEGACY_SPLIT))
    store.reset_for_tests()
    config.save(cfg)
    loop = _loop()
    loop.tick()
    loop.tick()
    raised, before = _raised(loop), hub.events()
    hub.stop() if how == "stopped" else hub.freeze()
    for _ in range(3):
        one = threading.Thread(target=loop.tick, daemon=True)  # a round that hangs fails here, and teardown thaws
        one.start()
        one.join(STATUS_LIMIT)
        assert not one.is_alive(), "the round hangs"
    hub.start() if how == "stopped" else hub.thaw()
    loop.tick()
    assert hub.events() - before == Counter({"enterprise.db_state": 2})
    assert _raised(loop) == raised


def _sql(hub, statement):
    with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres") as conn:
        conn.execute(statement)


@contextlib.contextmanager
def _pool_full():
    """Every connection of the service's read pool held by other threads."""
    stop, taken, service = threading.Event(), [], store.get("service")

    def keep():
        with contextlib.suppress(Exception):
            with service.read.plain():
                taken.append(1)
                stop.wait(120)
    threads = [threading.Thread(target=keep, daemon=True) for _ in range(40)]
    for one in threads:
        one.start()
    time.sleep(1.5)
    try:
        assert taken
        yield
    finally:
        stop.set()
        for one in threads:
            one.join(20)


_UNREAD = {"restore": "restore", "schema": "schema", "pool": "busy"}  # state -> a word its advice must have


@contextlib.contextmanager
def _unreadable(hub, state):
    if state == "restore":
        marker = conninfo.restore_pending_path()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text('<restore-pending restore_id="0b0f4c1e" step="swap"/>\n', encoding="utf-8")
        try:
            yield
        finally:
            marker.unlink()
    elif state == "schema":
        _sql(hub, "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                  "WHERE datname = 'spoolwarden' AND pid <> pg_backend_pid()")
        _sql(hub, "ALTER TABLE restore_state.restore_pending RENAME TO restore_pending_away")
        store.reset_for_tests()
        try:
            yield
        finally:
            _sql(hub, "ALTER TABLE restore_state.restore_pending_away RENAME TO restore_pending")
            store.reset_for_tests()
    else:
        with _pool_full():
            yield


@pytest.mark.parametrize("state", list(_UNREAD))
def test_rows_that_cannot_be_read_change_no_alert(hub, state):
    full: list = []  # "now" while the pool is to be taken for the reading of the rows

    def rows():
        if full:
            with _pool_full():
                return status.collect()
        return status.collect()
    loop = _loop(rows)
    loop.tick()
    loop.tick()
    raised, before = _raised(loop), hub.events()
    if state == "pool":
        full.append("now")
        for _ in range(3):
            loop.tick()
        full.clear()
    else:
        with _unreadable(hub, state):
            for _ in range(3):
                loop.tick()
    loop.tick()
    new = hub.events() - before
    assert not {kind for kind in new if kind.startswith("check.") or kind in ("condition.cleared",
                                                                             "enterprise.db_state")}, new
    assert _raised(loop) == raised


@pytest.mark.parametrize("state", list(_UNREAD))
def test_the_advice_names_what_is_wrong(hub, state):
    config.load()
    with _unreadable(hub, state):
        found = status.collect()
        text = report.build(journal_fn=lambda *_a: [])
    said = [f"{row.text} {row.fix}" for row in found if row.state == status.FAIL]
    assert any(_UNREAD[state] in one.lower() for one in said), said
    assert not [one for one in _database_words(said) if "unreachable" in one.lower()], said     # one word (D661 F5)
    assert not [one for one in said
                if "does not answer" in one or "did not answer" in one or "alerts.xml" in one], said
    assert any(row.key == "hub.alerts-waiting" and "alerts" in row.text.lower() for row in found), found
    text_web = _cli("web", "status")[0].lower()
    assert "start postgresql" not in text_web, text_web
    if state == "restore":
        assert any("enterprise db restore --resume" in one for one in said)
        assert "## Settings\n(unavailable)" in text


@pytest.mark.parametrize("back", ["still_away", "before_the_first_round"])
def test_a_restarted_hub_keeps_one_event_at_each_end(hub, back):
    loop = _loop()
    loop.tick()
    loop.tick()
    raised, before = _raised(loop), hub.events()
    hub.stop()
    loop.tick()
    store.reset_for_tests()
    if back == "still_away":
        _loop().tick()
        hub.start()
    else:
        hub.start()
    loop = _loop()
    loop.tick()
    loop.tick()
    new = hub.events() - before
    assert new["enterprise.db_state"] == 2 and not new["check.failed"], new
    assert _raised(loop) == raised


# a Hub's watcher in its own user and mount namespace, its state folder on a disk of 512 KiB; one command a line
_ON_A_SMALL_DISK = r"""
import os, shutil, subprocess, sys
from spoolwarden import config, database_ask, event_sink, watch
from spoolwarden.enterprise.store import audit_spool
state = config.paths().state
aside = state.with_name("state-aside")
shutil.copytree(state, aside)
subprocess.run(["mount", "-t", "tmpfs", "-o", f"size=512k,mode={state.stat().st_mode & 0o7777:o}", "disk",
                str(state)], check=True)
shutil.copytree(aside, state, dirs_exist_ok=True)
loop = watch.Loop(event_sink.StoreSink(), rows=lambda: [], devices=lambda: [])
filler = state / "filler"
for line in sys.stdin:
    command = line.strip()
    if command == "fill":
        with open(filler, "wb", buffering=0) as out:
            for size in (4096, 1):
                try:
                    while True:
                        out.write(b"x" * size)
                except OSError:
                    pass
        assert os.statvfs(state).f_bfree == 0
    elif command == "free":
        filler.unlink()
    elif command == "drain":
        list(audit_spool.drain(source="service"))
    else:
        database_ask._HEARD.clear()     # the rounds here stand minutes apart, not milliseconds
        loop.tick()
    print("done", flush=True)
"""

_FULL_DISK = {  # when the disk is full -> what happens, in order
    "start": ("tick", "fill", "stop", "tick", "tick", "free", "tick", "up", "tick", "tick"),
    "end": ("tick", "stop", "tick", "fill", "up", "tick", "tick", "free", "tick", "tick"),
    "both": ("tick", "fill", "stop", "tick", "tick", "up", "tick", "tick", "free", "tick")}


def _db_states(hub) -> list:
    """The state each stored outage event says, oldest first."""
    hub.events()  # what waits in the spool goes in
    with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres") as conn:
        found = conn.execute("SELECT to_jsonb(e)::text FROM audit.event e WHERE kind = 'enterprise.db_state' "
                             "ORDER BY id").fetchall()
    return sorted("unreachable" if "unreachable" in row[0] else "reachable" for row in found)


@pytest.mark.parametrize("when", list(_FULL_DISK))
def test_a_full_disk_loses_no_end_of_the_outage(hub, when, tmp_path):
    store.reset_for_tests()
    with open(tmp_path / "child.log", "w", encoding="utf-8") as errors:
        child = subprocess.Popen(["unshare", "--user", "--mount", "--map-current-user", "--keep-caps", sys.executable,
                                  "-c", _ON_A_SMALL_DISK], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=errors, env=_root_env(), text=True)
        try:
            for command in (*_FULL_DISK[when], "drain"):
                if command in ("stop", "up"):
                    hub.stop() if command == "stop" else hub.start()
                    continue
                child.stdin.write(command + "\n")
                child.stdin.flush()
                assert child.stdout.readline() == "done\n", (tmp_path / "child.log").read_text()[-4000:]
        finally:
            child.kill()
            child.wait()
    assert _db_states(hub) == ["reachable", "unreachable"], (tmp_path / "child.log").read_text()[-4000:]


def test_a_locked_table_holds_only_what_it_hides(hub, caplog):
    loop = _loop()
    loop.tick()
    loop.tick()
    raised, before = _raised(loop), hub.events()
    cert = config.paths().etc / "cert.pem"
    kept = cert.read_bytes()
    with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres") as holder:
        holder.execute("LOCK TABLE devices.reader_token IN ACCESS EXCLUSIVE MODE")
        cert.unlink()
        loop.tick()
        failed = _raised(loop) - raised
        assert len(failed) == 1, failed
        loop.tick()
        found = status.collect()
        assert any(row.key == "hub.alerts-waiting" for row in found), found
        cert.write_bytes(kept)
        loop.tick()
        assert _raised(loop) == raised
        holder.rollback()
    loop.tick()
    new = hub.events() - before
    assert new == Counter({"check.failed": 1, "check.ok": 1}), new
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith("alerts ")]
    begun = [one for one in said if one.startswith("alerts wait:")]
    ended = [one for one in said if one.startswith("alerts no longer wait")]
    assert begun and len(begun) == len(set(begun)) == len(ended), said


@contextlib.contextmanager
def _file_gone(hub):
    """The file of one table is not there; the server runs."""
    with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres") as conn:
        name = conn.execute("SELECT pg_relation_filepath('devices.reader_token')").fetchone()[0]
    held, aside = hub.data / name, hub.root / "table-file"
    hub.stop()
    held.rename(aside)
    hub.start()
    store.reset_for_tests()
    try:
        yield
    finally:
        hub.stop()
        held.unlink(missing_ok=True)
        aside.rename(held)
        hub.start()
        store.reset_for_tests()


@contextlib.contextmanager
def _reader_tokens_held(hub):
    with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres") as holder:
        holder.execute("LOCK TABLE devices.reader_token IN ACCESS EXCLUSIVE MODE")
        try:
            yield
        finally:
            holder.rollback()


@pytest.mark.parametrize("state", ["lock", "file_gone", "pool"])
def test_a_database_that_answers_raises_what_it_can_read(hub, state):
    full: list = []  # "now" while the pool is to be taken for the reading of the rows

    def rows():
        if full:
            with _pool_full():
                return status.collect()
        return status.collect()
    loop = _loop(rows)
    loop.tick()
    loop.tick()
    raised, before = _raised(loop), hub.events()
    cert = config.paths().etc / "cert.pem"
    kept = cert.read_bytes()
    held = {"lock": _reader_tokens_held, "file_gone": _file_gone}.get(state)
    with held(hub) if held else contextlib.nullcontext():
        if not held:
            full.append("now")
        cert.unlink()
        for _ in range(3):
            loop.tick()
        assert "check:hub.certificate" in _raised(loop) - raised
        said = [f"{row.text} {row.fix}" for row in rows() if row.state == status.FAIL or row.key == "hub.alerts-waiting"]
        assert not [one for one in _database_words(said) if "does not answer" in one or "unreachable" in one], said
        if state == "file_gone":
            assert any("58P01" in one for one in said), said
        full.clear()
    cert.write_bytes(kept)
    loop.tick()
    loop.tick()
    new = hub.events() - before
    assert not new["enterprise.db_state"] and new["check.failed"] == new["check.ok"] == 1, new
    assert _raised(loop) == raised


_IN_NAMESPACE = "AT02_OWN_MOUNTS"  # set for the run that may mount a disk of its own


@pytest.mark.parametrize("disk", ["rounds", "no_init_file"])
def test_a_full_database_disk_is_no_outage(request, tmp_path, disk):
    """The database's own disk is really full while the Hub's is not: the server goes on answering."""
    if not os.environ.get(_IN_NAMESPACE):
        done = subprocess.run(["unshare", "--user", "--mount", "--map-current-user", "--keep-caps", sys.executable,
                               "-m", "pytest", f"{__file__}::{request.node.name}", "-q", "-p", "no:cacheprovider", "--show-capture=no",
                               f"--basetemp={tmp_path / 'inner'}"], env={**os.environ, _IN_NAMESPACE: "1"},
                              capture_output=True, text=True, timeout=600)
        assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-2000:]
        return
    hub = request.getfixturevalue("hub")
    hub.stop()
    aside = hub.root / "cluster-aside"
    shutil.copytree(hub.data, aside, symlinks=True)
    size = sum(f.stat().st_size for f in aside.rglob("*") if f.is_file()) // 1048576 + 60
    subprocess.run(["mount", "-t", "tmpfs", "-o", f"size={size}m,mode=0700", "disk", str(hub.data)], check=True)
    try:
        shutil.copytree(aside, hub.data, symlinks=True, dirs_exist_ok=True)
        hub.start()
        store.reset_for_tests()
        _no_init_file_rounds(hub) if disk == "no_init_file" else _full_disk_rounds(hub)
    finally:
        store.reset_for_tests()
        with contextlib.suppress(Exception):
            hub.stop()
        subprocess.run(["umount", "-l", str(hub.data)], check=True)
        shutil.copytree(aside, hub.data, symlinks=True, dirs_exist_ok=True)


def _full_disk_rounds(hub):
    grow: list = []  # one entry per round on the full disk: more long rows, so that storing them needs new pages

    def rows():
        more = [status.Row(status.FAIL, f"part {n} {i} " + "x" * 1500, key=f"test.part-{n}-{i}", group="Hub")
                for n in range(len(grow)) for i in range(12)]
        return status.collect() + more
    loop = _loop(rows)
    loop.tick()
    loop.tick()
    raised, before = _raised(loop), hub.events()
    cert = config.paths().etc / "cert.pem"
    filler = hub.data / "filler"
    # logged in while there is room: a full disk can refuse a new login (no room for the server's init file)
    admin = psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres", autocommit=True)
    with open(filler, "wb", buffering=0) as out, contextlib.suppress(OSError):
        while True:
            out.write(b"x" * 4096)
    cert.unlink()
    for _ in range(4):
        grow.append(1)
        loop.tick()
        admin.execute("SELECT 1")   # it answers
    waiting = [f.read_text(encoding="utf-8") for f in audit_spool.spool_dir("service").glob("2*.xml")]
    assert waiting, "nothing failed to be stored: the disk was not full enough"
    said = [f"{row.text} {row.fix}" for row in status.collect()]
    assert not [one for one in _database_words(said) if "does not answer" in one or "unreachable" in one], said
    admin.close()
    filler.unlink()
    grow.clear()
    loop.tick()
    new = hub.events() - before
    assert not new["enterprise.db_state"] and not new["audit.spool_broken"], new
    assert "check:hub.certificate" in _raised(loop) - raised


def _refused_but_there(loop, words):
    """Rounds while a new connection is refused and the pool's one answers: no outage, the refusal is a fault of its
    own with the server's words, and an unrelated failing check is raised."""
    for _ in range(3):
        loop.tick()
    assert "check:test.other" in _raised(loop)
    with database_ask.once():
        database_ask.ask()
        said = [row.text for row in status.waiting_rows() if row.key == "hub.database-refuses"]
    assert said and words in said[0], said
    assert not watch._outage_mark().exists()


def _other_rows(failing):
    """The Checks, and one unrelated row that fails once `failing` says so."""
    def rows():
        other = status.Row(status.FAIL if failing else status.OK, "other", key="test.other", group="Hub")
        return [other, *status.collect()]
    return rows


def _no_init_file_rounds(hub):
    failing: list = []  # one entry once the unrelated check is to fail
    loop = _loop(_other_rows(failing))
    loop.tick()
    loop.tick()
    before = hub.events()
    for cached in [*hub.data.glob("global/pg_internal.init"), *hub.data.glob("base/*/pg_internal.init")]:
        cached.unlink()     # first: what they free must be filled too, or the server writes them again
    filler = hub.data / "filler"
    with open(filler, "wb", buffering=0) as out, contextlib.suppress(OSError):
        while True:
            out.write(b"x" * 4096)
    failing.append(1)
    _refused_but_there(loop, "could not write init file")
    filler.unlink()
    loop.tick()
    assert not (hub.events() - before)["enterprise.db_state"]


def _refuse_logins(hub):
    """From now every new login of anyone but postgres is refused; the returned call undoes it."""
    path = hub.data / "pg_hba.conf"
    was = path.read_text()
    path.write_text("host all postgres 127.0.0.1/32 trust\nhost all all 127.0.0.1/32 reject\n" + was)
    _sql(hub, "SELECT pg_reload_conf()")
    time.sleep(1)

    def back():
        path.write_text(was)
        _sql(hub, "SELECT pg_reload_conf()")
        time.sleep(1)
    return back


def _take_every_slot(hub):
    """Other clients take every ordinary connection slot; the returned call gives them back."""
    path = hub.data / "pg_hba.conf"
    path.write_text("host all rvfill 127.0.0.1/32 trust\n" + path.read_text())
    _sql(hub, "CREATE ROLE rvfill LOGIN")
    _sql(hub, "GRANT CONNECT ON DATABASE spoolwarden TO rvfill")
    with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres",
                         autocommit=True) as conn:     # not inside a transaction
        conn.execute("ALTER SYSTEM SET max_connections=40")
    hub.stop()
    hub.start()
    store.reset_for_tests()

    def take():
        held = []
        with contextlib.suppress(psycopg.OperationalError):
            while True:
                held.append(psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="rvfill"))
        return lambda: ([one.close() for one in held], time.sleep(0.5))
    return take


@pytest.mark.parametrize("how, words", [("login", "pg_hba.conf"), ("slots", "connection slots")])
def test_a_refusal_with_a_living_connection_is_no_outage(hub, how, words):
    take = _take_every_slot(hub) if how == "slots" else lambda: _refuse_logins(hub)
    failing: list = []  # one entry once the unrelated check is to fail
    loop = _loop(_other_rows(failing))
    loop.tick()
    loop.tick()
    before = hub.events()
    back = take()
    try:
        failing.append(1)
        _refused_but_there(loop, words)
    finally:
        back()
    loop.tick()
    assert not (hub.events() - before)["enterprise.db_state"]


def _told(hub) -> list:
    """The data of each stored outage event, oldest first."""
    hub.events()
    with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres") as conn:
        return [dict(zip(names, values)) for names, values in conn.execute(
            "SELECT value_names, value_values FROM audit.event WHERE kind = 'enterprise.db_state' ORDER BY id")]


def _cut(hub):
    """Every connection of the Hub's ends."""
    _sql(hub, "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
              "WHERE usename <> 'postgres' AND usename IS NOT NULL")


_BY_RULES = [{"state": "refused", "reason": "rules"}, {"state": "reachable"}]  # one refusal by pg_hba.conf, told


def _in_mode(hub, mode):
    if mode == dm.LEGACY_SPLIT:
        cfg = config.load()
        _write_record(dm.Record(mode=dm.LEGACY_SPLIT))
        store.reset_for_tests()
        config.save(cfg)


@pytest.mark.parametrize("mode", [dm.ENTERPRISE_PG, dm.LEGACY_SPLIT])
@pytest.mark.parametrize("how", ["from_the_start", "pool_cut", "an_hour", "restarted"])
def test_a_refused_login_with_no_connection_is_one_event_at_each_end(hub, how, mode, monkeypatch):
    _in_mode(hub, mode)
    loop = _loop()
    loop.tick()
    loop.tick()
    before = len(_told(hub))
    if how == "from_the_start":
        store.reset_for_tests()
        loop = _loop()
    back = _refuse_logins(hub)
    try:
        if how != "from_the_start":
            _cut(hub)
        hub.silent()
        loop.tick()
        assert watch._read_mark(keep=True)["refused"] == "rules"
        if how == "an_hour":
            real = watch.elapsed.seconds
            monkeypatch.setattr(watch.elapsed, "seconds", lambda: real() + 3600)
            loop.tick()
        if how == "restarted":
            store.reset_for_tests()
            loop = _loop()
            loop.tick()
    finally:
        back()
    loop.tick()
    assert _told(hub)[before:] == _BY_RULES
    assert not watch._outage_mark().exists()
    with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres") as conn:
        start, end = [at for (at,) in conn.execute("SELECT at FROM audit.event WHERE kind = 'enterprise.db_state' "
                                                   "ORDER BY id")][before:]
    assert end - start >= timedelta(seconds=3500 if how == "an_hour" else 0), (start, end)


@pytest.mark.parametrize("first", ["outage", "refused"])
def test_an_outage_and_a_refusal_with_no_answer_between_are_one_story(hub, first):
    loop = _loop()
    loop.tick()
    loop.tick()
    before = len(_told(hub))
    back = None
    try:
        if first == "outage":
            hub.stop()
            loop.tick()
            path = hub.data / "pg_hba.conf"
            was = path.read_text()
            path.write_text("host all postgres 127.0.0.1/32 trust\nhost all all 127.0.0.1/32 reject\n" + was)
            hub.start()

            def back():
                path.write_text(was)
                _sql(hub, "SELECT pg_reload_conf()")
                time.sleep(1)
            store.reset_for_tests()
            hub.silent()
            loop.tick()
        else:
            back = _refuse_logins(hub)
            _cut(hub)
            hub.silent()
            loop.tick()
            hub.stop()
            hub.silent()
            loop.tick()
            hub.start()
        assert watch._outage_mark().exists()
    finally:
        if back:
            back()
    loop.tick()
    loop.tick()
    assert _told(hub)[before:] == ([{"state": "unreachable"}, {"state": "reachable"}] if first == "outage"
                                   else _BY_RULES)


@pytest.mark.parametrize("wrong", ["1970", "+400"])
def test_a_clock_set_wrong_while_refused_stores_no_impossible_time(hub, monkeypatch, wrong):
    set_to = _clock(monkeypatch)
    loop = _loop()
    loop.tick()
    loop.tick()
    before, began = len(_told(hub)), datetime.now(timezone.utc)
    back = _refuse_logins(hub)
    try:
        _cut(hub)
        hub.silent()
        set_to(wrong)
        loop.tick()
        set_to(None)
    finally:
        back()
    loop.tick()
    assert _told(hub)[before:] == _BY_RULES
    with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres") as conn:
        times = [at for (at,) in conn.execute("SELECT at FROM audit.event WHERE kind = 'enterprise.db_state'")]
    assert all(began - timedelta(minutes=1) < at < datetime.now(timezone.utc) + timedelta(minutes=1)
               for at in times), times


def test_a_wrong_password_is_told_without_the_servers_words(hub, monkeypatch):
    loop = _loop()
    loop.tick()
    loop.tick()
    before = len(_told(hub))
    path = hub.data / "pg_hba.conf"
    was = path.read_text()      # the rig's logins need no password: from here on they do, and the Hub's is wrong
    path.write_text("host all postgres 127.0.0.1/32 trust\nhost all all 127.0.0.1/32 scram-sha-256\n" + was)
    try:
        _sql(hub, "SELECT pg_reload_conf()")
        time.sleep(1)
        monkeypatch.setenv("PGPASSWORD", "wrong")
        _cut(hub)
        hub.silent()
        loop.tick()
        assert watch._read_mark(keep=True)["refused"] == "password"
    finally:
        path.write_text(was)
        _sql(hub, "SELECT pg_reload_conf()")
        time.sleep(1)
    loop.tick()
    assert _told(hub)[before:] == [{"state": "refused", "reason": "password"}, {"state": "reachable"}]


@pytest.mark.parametrize("words, code", [
    ('password authentication failed for user "sw_pg_hba.conf"', "password"),
    ('pg_hba.conf rejects connection for host "10.1.2.3", user "a", database "b", no encryption', "rules"),
    ('no pg_hba.conf entry for host "10.1.2.3", user "a", database "b", no encryption', "rules"),
    ('role "a" is not permitted to log in', "login_off"), ('role "a" does not exist', "no_role"),
    ('database "b" does not exist', "no_database"), ('permission denied for database "b"', "no_permission"),
    ("remaining connection slots are reserved for roles with the SUPERUSER attribute", "slots"),
    ("sorry, too many clients already", "slots"), ('too many connections for role "a"', "slots"),
    ('database "b" is not currently accepting connections', "closed"), ("could not write init file", "other")])
def test_a_refusal_has_a_code_and_a_sentence(words, code):
    assert database_ask.refusal_code(words) == code
    title, text = alerts_api.words({"kind": "enterprise.db_state", "data": {"state": "refused", "reason": code}})
    assert title == "Enterprise database state: refused"
    assert text == "refused, " + alerts_api.say(f"event_enterprise_db_refused_{code}")
    assert "_" not in text and '"' not in text


def test_a_note_without_a_kind_is_an_outage(hub):
    loop = _loop()
    loop.tick()
    loop.tick()
    before = len(_told(hub))
    hub.stop()
    loop.tick()
    held = watch._read_mark()
    del held["refused"]     # a note of the form before the kind was kept
    watch._write_mark(held)
    hub.start()
    store.reset_for_tests()
    loop = _loop()
    loop.tick()
    assert _told(hub)[before:] == [{"state": "unreachable"}, {"state": "reachable"}]


def test_a_pool_closed_as_it_is_asked_is_a_closed_pool(hub, monkeypatch):
    connector, _write = _connectors()
    monkeypatch.setattr(pool, "_check_before_connect", connector.close)
    with pytest.raises(StoreUnavailable):
        _use(connector)


def test_a_refused_login_with_no_connection_is_told_on_the_page(hub):
    loop = _loop()
    loop.tick()
    loop.tick()
    store.reset_for_tests()
    hub.silent()
    back = _refuse_logins(hub)
    try:
        for _ in range(2):
            loop.tick()
        with database_ask.once():
            database_ask.ask()
            said = [row.text for row in status.waiting_rows() if row.key == "hub.database-refuses"]
        assert said and "pg_hba.conf" in said[0], said
    finally:
        back()


@contextlib.contextmanager
def _held(pool_name):
    """Every connection of one of the service's pools held by other threads."""
    stop, taken, connector = threading.Event(), [], getattr(store.get("service"), f"_{pool_name}_connector")

    def keep():
        with contextlib.suppress(Exception), connector.connection():
            taken.append(1)
            stop.wait(120)
    threads = [threading.Thread(target=keep, daemon=True) for _ in range(40)]
    for one in threads:
        one.start()
    time.sleep(1.5)
    try:
        assert taken
        yield
    finally:
        stop.set()
        for one in threads:
            one.join(20)


@pytest.mark.parametrize("case", ["pages", "read_full", "write_full", "both_full", "one_hangs"])
def test_a_living_database_that_refuses_logins_is_never_away(hub, case):
    loop = _loop()
    loop.tick()
    loop.tick()
    for pool_name in ("read", "write"):     # each pool has a connection open
        with getattr(store.get("service"), f"_{pool_name}_connector").connection():
            pass
    before = hub.events()
    stop = threading.Event()

    def page():
        while not stop.is_set():
            status.collect()
    pages = [threading.Thread(target=page, daemon=True) for _ in range(2 if case == "pages" else 0)]
    with contextlib.ExitStack() as held:
        if case in ("read_full", "both_full"):
            held.enter_context(_held("read"))
        if case in ("write_full", "both_full"):
            held.enter_context(_held("write"))
        if case == "one_hangs":
            with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres") as conn:
                backend = conn.execute("SELECT max(pid) FROM pg_stat_activity WHERE datname = 'spoolwarden' "
                                       "AND pid <> pg_backend_pid()").fetchone()[0]
        back = _refuse_logins(hub)
        try:
            if case == "one_hangs":
                os.kill(backend, signal.SIGSTOP)
                hub.frozen.append(backend)
            for one in pages:
                one.start()
            for _ in range(3):
                loop.tick()
                assert watch._outage_mark().exists() is (case == "both_full")
        finally:
            stop.set()
            for one in pages:
                one.join(60)
            hub.thaw()
            back()
    loop.tick()
    assert (hub.events() - before)["enterprise.db_state"] == (2 if case == "both_full" else 0)


def test_a_server_that_is_starting_is_away(hub):
    loop = _loop()
    loop.tick()
    loop.tick()
    before = hub.events()
    hub.stop()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(50)
    body = b"SFATAL\0VFATAL\0C57P03\0Mthe database system is starting up\0\0"

    def answer():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with contextlib.suppress(OSError):
                if conn.recv(4096)[4:8] == b"\x04\xd2\x16\x2f":
                    conn.sendall(b"N")
                    conn.recv(4096)
                conn.sendall(b"E" + (len(body) + 4).to_bytes(4, "big") + body)
                conn.close()
    threading.Thread(target=answer, daemon=True).start()
    point_at(hub.root, listener.getsockname()[1])
    try:
        loop.tick()
        loop.tick()
        assert watch._read_mark(keep=True)["refused"] == ""
    finally:
        listener.close()
        point_at(hub.root, hub.port)
        hub.start()
    loop.tick()
    assert (hub.events() - before)["enterprise.db_state"] == 2


class _Reader(BaseHTTPRequestHandler):
    """A healthy Label Reader."""

    def do_GET(self):
        body = json.dumps({"status": "ok", "version": "1.0", "api_version": 1, "tiers": {"cpu": {"usable": True}},
                           "revise": False, "auth_required": False}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.mark.parametrize("how", ["lock", "pool"])
def test_unreadable_settings_raise_no_alert_about_a_healthy_label_reader(hub, how, monkeypatch):
    served = ThreadingHTTPServer(("127.0.0.1", 0), _Reader)
    threading.Thread(target=served.serve_forever, daemon=True).start()
    cfg = config.load()
    cfg["modules"]["local_intake"] = True
    cfg["local_intake"] = {"url": f"http://127.0.0.1:{served.server_port}", "tier": "auto"}
    config.save(cfg)
    real, on = config.load, []

    def load(*args, **kwargs):  # the pool is full only while the settings are read
        if not on:
            return real(*args, **kwargs)
        on.clear()
        with _pool_full():
            return real(*args, **kwargs)

    def rows():
        if how == "pool":
            on.append(1)
        return status.collect()
    loop = _loop(rows)
    loop.tick()
    loop.tick()
    raised, before = _raised(loop), hub.events()
    try:
        if how == "pool":
            monkeypatch.setattr(config, "load", load)
            loop.tick()
            assert _raised(loop) == raised
            monkeypatch.setattr(config, "load", real)
            on.clear()
        else:
            with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres") as conn:
                conn.execute("LOCK TABLE ops.hub_document IN ACCESS EXCLUSIVE MODE")
                loop.tick()
                loop.tick()
        assert _raised(loop) == raised
        how_now = hub.events() - before
        assert not [kind for kind in how_now if kind.startswith(("check.", "condition."))], how_now
    finally:
        served.shutdown()
        served.server_close()


def test_a_lock_on_the_singleton_row_is_not_called_unreachable(hub):
    loop = _loop()
    loop.tick()
    loop.tick()
    with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres") as conn:
        conn.execute("LOCK TABLE sw_meta.datastore_singleton IN ACCESS EXCLUSIVE MODE")
        found = status.collect()
    said = [row.text for row in found if row.key == "hub.enterprise-db"]
    assert said and "could not be read" in said[0] and "unreachable" not in said[0], said


_WRONG = {"1970": datetime(1970, 1, 2, tzinfo=timezone.utc), "1999": datetime(1999, 6, 1, tzinfo=timezone.utc),
          "+3": timedelta(days=3), "+400": timedelta(days=400)}  # a wrong clock: a date, or how far ahead


def _clock(monkeypatch):
    """`watch`'s clock, set wrong by name and right again by None."""
    shift = [timedelta()]  # how far this machine's clock is off

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + shift[0]

    monkeypatch.setattr(watch, "datetime", Clock)

    def set_to(wrong):
        value = _WRONG.get(wrong, timedelta())
        shift[0] = value - datetime.now(timezone.utc) if isinstance(value, datetime) else value
    return set_to


# S the server stops, U it is up, T a round, w the clock goes wrong, r it is right, R the Hub restarts
_CLOCKS = {"start_away": "wSTTrTUTT", "start_up": "SwTUTrTT", "end": "STUwTTrTT", "end_restart": "STUwTRTrRTT",
           "both_restart": "SwTRTUTRrTT", "throughout": "wSTUTrTT"}


@pytest.mark.parametrize("wrong", list(_WRONG))
@pytest.mark.parametrize("steps", list(_CLOCKS))
def test_a_time_that_cannot_be_true_is_never_stored(hub, monkeypatch, steps, wrong):
    set_to = _clock(monkeypatch)
    loop = _loop()
    loop.tick()
    loop.tick()
    before, began = hub.events(), datetime.now(timezone.utc)
    for step in _CLOCKS[steps]:
        if step == "S":
            hub.stop()
        elif step == "U":
            hub.start()
            store.reset_for_tests()
        elif step == "T":
            loop.tick()
        elif step == "R":
            store.reset_for_tests()
            loop = _loop()
        else:
            set_to(wrong if step == "w" else None)
    new = hub.events() - before
    assert new["enterprise.db_state"] == 2 and not new["audit.spool_broken"], new
    with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres") as conn:
        times = [at for (at,) in conn.execute("SELECT at FROM audit.event "
                                              "WHERE kind = 'enterprise.db_state' ORDER BY at")]
    assert all(began - timedelta(minutes=1) < at < datetime.now(timezone.utc) + timedelta(minutes=1)
               for at in times), times
    assert not watch._outage_mark().exists()


class _Killed(BaseException):
    """The Hub process ends here: nothing in the watcher catches it."""


def _kill_at(monkeypatch, number, side) -> list:
    """End the process before or after the `number`th write of the mark or of an event; returns the writes made."""
    made: list = []  # one entry per write reached

    def wrap(real):
        def run(*args, **kwargs):
            made.append(1)
            if len(made) == number and side == "before":
                raise _Killed()
            out = real(*args, **kwargs)
            if len(made) == number and side == "after":
                raise _Killed()
            return out
        return run
    monkeypatch.setattr(watch, "_write_mark", wrap(watch._write_mark))
    monkeypatch.setattr(event_sink.StoreSink, "keep", wrap(event_sink.StoreSink.keep))
    return made


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("number", range(1, 6))
def test_a_hub_killed_between_an_event_and_its_mark_stores_each_once(hub, number, side, monkeypatch):
    # the writes of one outage: mark, then the mark with both times, start, end, mark removed
    loop = _loop()
    loop.tick()
    before = hub.events()
    with monkeypatch.context() as patch:
        made = _kill_at(patch, number, side)
        with contextlib.suppress(_Killed):
            hub.stop()
            loop.tick()
            hub.start()
            loop.tick()
        assert len(made) >= number
    with contextlib.suppress(Exception):
        hub.start()
    store.reset_for_tests()
    loop = _loop()
    loop.tick()
    loop.tick()
    stored = (hub.events() - before)["enterprise.db_state"]
    # ended before anything was on disk: that outage left nothing behind
    assert stored == (0 if (number, side) == (1, "before") else 2), stored
    assert not watch._outage_mark().exists()


def test_back_and_forth_ten_times_is_ten_starts_and_ten_ends(hub):
    loop = _loop()
    loop.tick()
    before = hub.events()
    for _ in range(10):
        hub.stop()
        loop.tick()
        hub.start()
        loop.tick()
    assert (hub.events() - before)["enterprise.db_state"] == 20
    assert _db_states(hub).count("unreachable") == 10


def _connectors() -> tuple:
    service = store.get("service")
    return service._read_connector, service._write_connector


def _use(connector):
    """One statement over a connection of `connector`."""
    with connector.connection() as conn:
        conn.execute("SELECT 1")


def _together(number, work):
    """`work` in `number` threads at once."""
    threads = [threading.Thread(target=work, daemon=True) for _ in range(number)]
    for one in threads:
        one.start()
    for one in threads:
        one.join(120)


def test_an_outage_with_traffic_leaves_both_pools_usable(hub):
    connectors = _connectors()
    for connector in connectors:
        _use(connector)
    hub.stop()
    for connector in connectors:
        def four_reads(connector=connector):
            for _ in range(4):
                with contextlib.suppress(StoreUnavailable):
                    _use(connector)
        _together(24, four_reads)    # more callers give up than the queue takes
    time.sleep(7)    # longer than a pool retries one connection
    hub.start()
    for connector in connectors:
        _use(connector)


def test_refused_logins_skip_the_reads_and_keep_the_pools_usable(hub):
    loop = _loop()
    loop.tick()
    loop.tick()
    for connector in _connectors():
        _use(connector)
    before = hub.events()
    back = _refuse_logins(hub)
    try:
        _sql(hub, "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                  "WHERE usename <> 'postgres' AND usename IS NOT NULL")
        for _ in range(3):
            began = time.monotonic()
            loop.tick()
            assert time.monotonic() - began < STATUS_LIMIT + 5, "the round read all the same"
        with database_ask.once():
            database_ask.ask()
            assert database_ask.whole() == "login_refused" and not database_ask.away()
            said = {row.key: row.text for row in status.waiting_rows()}
        assert "pg_hba.conf" in said["hub.database-refuses"]
        assert "refuses the Hub's login" in said["hub.alerts-waiting"], said
    finally:
        back()
    for connector in _connectors():
        began = time.monotonic()
        _use(connector)
        assert time.monotonic() - began < 5
    loop.tick()
    assert (hub.events() - before)["enterprise.db_state"] == 2


def test_a_full_queue_of_waiting_callers_is_answered_busy_at_once(hub):
    connector, _write = _connectors()
    size, waiting = connector._spec.max_size, connector._spec.max_waiting
    stop = threading.Event()

    def hold():
        with contextlib.suppress(StoreUnavailable), connector.connection():
            stop.wait(60)

    def give_up():
        with contextlib.suppress(StoreUnavailable):
            _use(connector)
    holders = [threading.Thread(target=hold, daemon=True) for _ in range(size)]
    waiters = [threading.Thread(target=give_up, daemon=True) for _ in range(waiting)]
    try:
        for one in holders:
            one.start()
        _until(lambda: connector._taken == size)
        for one in waiters:
            one.start()
        _until(lambda: connector._pool.get_stats()["requests_waiting"] == waiting)
        began = time.monotonic()
        with pytest.raises(StoreBusy):
            _use(connector)
        assert time.monotonic() - began < 1
        for one in waiters:
            one.join(30)
        assert connector._pool.get_stats()["requests_waiting"] == 0, "callers that gave up are still counted"
    finally:
        stop.set()
        for one in holders:
            one.join(30)


def _until(true):
    end = time.monotonic() + 20
    while not true():
        assert time.monotonic() < end
        time.sleep(0.02)


def _page_since() -> datetime:
    """The time the Checks give for the database not answering."""
    with database_ask.once():
        database_ask.ask()
        said = [row.text for row in status.collect() if row.key == "hub.enterprise-db"]
    found = re.search(r"unreachable since ([0-9T:-]+Z)", said[0]) if said else None
    assert found, said
    return datetime.fromisoformat(found[1].replace("Z", "+00:00"))


@pytest.mark.parametrize("mode", [dm.ENTERPRISE_PG, dm.LEGACY_SPLIT])
def test_a_page_opened_late_gives_the_start_of_the_events(hub, mode):
    if mode == dm.LEGACY_SPLIT:
        cfg = config.load()
        _write_record(dm.Record(mode=dm.LEGACY_SPLIT))
        store.reset_for_tests()
        config.save(cfg)
    loop = _loop()
    loop.tick()
    loop.tick()
    hub.stop()
    loop.tick()    # the watcher notes the start
    time.sleep(10)
    probes._reset_health_state_for_tests()
    late = _page_since()
    store.reset_for_tests()    # the Hub starts again in the same outage
    probes._reset_health_state_for_tests()
    _loop().tick()
    restarted = _page_since()
    hub.start()
    loop = _loop()
    loop.tick()
    loop.tick()
    with psycopg.connect(host="127.0.0.1", port=hub.port, dbname="spoolwarden", user="postgres") as conn:
        hub.events()
        start = conn.execute("SELECT min(at) FROM audit.event WHERE kind = 'enterprise.db_state'").fetchone()[0]
    for said in (late, restarted):
        assert abs((said - start).total_seconds()) < 4, (late, restarted, start)
