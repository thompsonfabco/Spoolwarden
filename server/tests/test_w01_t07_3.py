"""T07-3, first piece: `datastore export-legacy` writes a converted Hub's data back as local files with a signed
report. The proof of a round trip: the database is filled by the import, written again, exported, read by the import
adapters, converted into a second empty database and exported once more, with the same digests."""
from __future__ import annotations

import inspect
import itertools
import json
import sys
import subprocess
import shutil
import time
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

import test_t06_1_delivery as delivery_sources
import test_t06_1_devices as device_sources
import test_t06_1_events as event_sources
import test_t06_1_intake as intake_sources
import test_t06_1_payload as payload_sources
import test_t06_1_state as state_sources
import test_w01_t03_9 as inventory_sources
import test_w01_t06_5b as filled_hub
from spoolwarden import config, datastore_mode as dm, hostlayout
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise.store import activation, admin_ops, conversion_freeze
from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.backup import policy as backup_policy
from spoolwarden.enterprise.store import import_registry, reverse_export as rx
from spoolwarden.import_adapters import core
from spoolwarden.inventory import import_look, save_records
from spoolwarden.profiles import statexml
from moved_store_fixtures import moved_pg  # noqa: F401 - the Hub in ENTERPRISE_PG
from sw_sources import split_enterprise  # noqa: F401 - the filled Hub

posix = pytest.mark.skipif(os.name != "posix", reason="owners and modes are those of the Linux Hub")  # Linux only
windows_lock = pytest.mark.skipif(os.name == "nt", reason="the command takes the transition lock, which the Windows Hub refuses "
                                  "(recovery_required: it has no mode transitions)")  # Linux Hub only
RUNS = itertools.count(1)       # a new run id for every import
CUTOVER = "cut-t07-3"           # the cutover id of the test database
SOURCE_MODULES = (delivery_sources, device_sources, event_sources, intake_sources, payload_sources,
                  state_sources, inventory_sources)     # the modules whose tests build one store's files each
OWN_FIXTURES = ("source", "filled")     # the fixtures of those modules that make the source folders


def _backup(folder: Path) -> Path:
    made = folder / "backup.zip.enc"    # stands for the verified backup; `_export_backup` has its own test
    made.write_bytes(b"backup")
    made.chmod(0o600)
    return made


def _convert(connection, source: core.Source) -> None:
    """Fill the empty database from `source` as a conversion does, and record the cutover."""
    run = f"{next(RUNS):032x}"
    ci.open_run(connection, run, CUTOVER, import_registry.ADAPTERS)
    ci.import_all(connection, connection, run, source, import_registry.ADAPTERS)
    with connection.transaction(), connection.cursor() as cur:
        activation._release_waiting(cur, run)
    connection.execute("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch) VALUES (%s, 1, 1)",
                       (CUTOVER,))


def _export(connection, live: core.Source, folder: Path, **change) -> dict:
    keys = folder.parent / "keys"       # where the test installation keeps its two halves
    keys.mkdir(exist_ok=True)
    args = {"backup": _backup, "private": keys / "export.key", "public": keys / "trust" / "export.pub",
            "forbidden": (), "owner": os.getuid(), "say": lambda text: None, **change}
    return rx.export(folder, connection, live, **args)


def _digests(folder: Path) -> dict:
    source = rx.source_of(folder)
    return {a.codes: core.run(a, source).digest for a in import_registry.ADAPTERS}


@pytest.fixture
def connection(pg_db, pg_cluster):
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_owner"), autocommit=True) as found:
        yield found


@pytest.fixture
def second(pg_cluster, pg_template_db, pg_db):
    """A second empty database, for converting an export again."""
    import psycopg
    from psycopg import sql

    import sw_pg

    name = f"{pg_db}_again"     # this test's own
    sw_pg._clone_for_test(pg_cluster, pg_template_db, name, psycopg, sql)
    try:
        with psycopg.connect(pg_cluster.conninfo(dbname=name, user="sw_owner"), autocommit=True) as found:
            yield found
    finally:
        with psycopg.connect(pg_cluster.conninfo(dbname="postgres"), autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def _empty_live(tmp_path: Path) -> core.Source:
    live = core.Source(*(tmp_path / "live" / n for n in rx.ROOTS))
    for name in rx.ROOTS:
        (tmp_path / "live" / name).mkdir(parents=True, exist_ok=True)
    return live


# ---------------------------------------------------------------- the registry

def test_every_registry_entry_has_a_writer():
    assert set(rx.WRITERS) == {a.codes for a in import_registry.ADAPTERS}
    rx.check_registry()
    silent = {codes[0] for codes, write in rx.WRITERS.items() if write is rx._nothing}
    assert silent == {"O09", *rx.NOT_CARRIED}
    with pytest.raises(rx.ExportRefused, match="Z99"):
        rx.check_registry((*import_registry.ADAPTERS, core.Adapter(("Z99",), 1, (), lambda source: iter(()))))


# ---------------------------------------------------------------- the round trip

@posix
def test_a_filled_hub_is_exported_after_new_writes_and_converts_again(split_enterprise, connection, second,
                                                                      tmp_path, monkeypatch):
    filled_hub._every_compared_store(split_enterprise)
    paths = config.paths()
    live = core.Source(paths.etc, paths.state, paths.web, split_enterprise.inventory, paths.backups)
    _convert(connection, import_look._copy(live, tmp_path / "snapshot"))
    before = connection.execute("SELECT count(*) FROM devices.hub").fetchone()[0]
    connection.execute("UPDATE inventory.spool SET payload = jsonb_set(payload::jsonb, '{used_weight}', '77.5')"
                       " WHERE id = (SELECT min(id) FROM inventory.spool)")
    first = tmp_path / "first"
    report = _export(connection, live, first)
    checked = rx.check(first, tmp_path / "keys" / "trust" / "export.pub", CUTOVER)
    assert checked == {**report, "age_seconds": checked["age_seconds"]}
    assert connection.execute("SELECT count(*) FROM devices.hub").fetchone()[0] == before
    assert any(b"77.5" in (first / p).read_bytes() for p in report["files"] if p.startswith("inventory/"))
    assert stat.S_IMODE(first.stat().st_mode) == 0o700
    loose = [p for p in first.rglob("*") if p.is_file() and stat.S_IMODE(p.stat().st_mode) & 0o022]
    assert loose == []
    _convert(second, rx.source_of(first))
    again = tmp_path / "again"
    _export(second, rx.source_of(first), again)
    assert _digests(again) == _digests(first)


# a source whose database rows no file can give back, and the words of the refusal: the import shortens a party text
# over 1,000 characters, so the event's hash no longer fits it
# the source whose import shortens a chained event's texts
SHORTENED = "test_long_party_texts_are_shortened_and_the_chain_stays"
# what the Hub writes itself after the move that this file does not write through the program and export again
NOT_PROVEN = ("usage and meter entries", "receipts and pending saves (only native/: no legacy file holds them)",
              "profile builds", "printer care", "webhooks", "print management", "the root-only tokens")


def _finished_save(live: core.Source) -> None:
    """The record of one finished save of a reader that linked a tag."""
    key = save_records.key_of("station:one", "s1")
    record = {"version": 1, "key": key, "save": "0" * 64, "authority": "a", "digest": "1" * 64,
              "at": "2026-01-01T00:00:00+00:00", "stamp": int(time.time()), "phase": "closed", "outcome": "done",
              "refusal": "", "uid": "04AABBCC", "keep_sealed": False, "tag": "linked", "placed": [], "exact": {},
              "filaments": {}, "total": 1, "rows": [{"number": 0, "id": 7, "registered": "r"}], "events": [],
              "result": {}, "lined": False, "history": None, "recorded": "done", "actor": {}, "batch": "b",
              "audited": False, "looks": 0, "why": ""}
    (live.state / save_records.FOLDER).mkdir(parents=True, exist_ok=True)
    (live.state / save_records.FOLDER / f"{key}.xml").write_bytes(save_records.render(record))


@posix
def test_stores_no_adapter_test_leaves_filled_round_trip(connection, tmp_path, monkeypatch, no_library):
    """The import report, the reference library, a finished save, the push key and the connector's sign-ins, and a
    deduction whose request left and has no answer yet."""
    live = _empty_live(tmp_path)
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(live.state))
    (live.state / "inventory-import-report.xml").write_bytes(inventory_sources._report(1).to_xml())
    payload_sources._adopt(tmp_path)
    usage = inventory_sources._bambu(live)     # the month file, then a settlement in the middle of its request
    print_id = inventory_sources.PRINT
    planned = inventory_sources._entry(inventory_sources.PLANNED, print_id=print_id)
    (usage / "usage" / f"settle-{print_id}.json").write_text(json.dumps({
        "v": 1, "print_id": print_id, "at": planned["at"], "job": "cube", "outcome": "finished",
        "rows": [{"id": inventory_sources.PLANNED, "n": 0, "state": "sending", "attempt": 1, "logged": False,
                  "published": False, "used_before": 4.0, "entry": planned}]}), encoding="utf-8")
    pem = "-----BEGIN PRIVATE KEY-----\nbWFkZS11cA==\n-----END PRIVATE KEY-----\n"
    (live.web / "vapid.pem").write_bytes(pem.encode())
    statexml.write(live.web / "oauth.json",
                   {"clients": {"c1": {"client_id": "c1", "client_secret": "made-up"}},
                    "access": {"a" * 64: {"client_id": "c1", "expires_at": 4102444800.0}}, "codes": {},
                    "refresh": {}, "used": {}, "sessions": {}}, mode=0o600, state_owned=False)
    _finished_save(live)
    _convert(connection, live)
    # the Hub takes the plan up again after the move and is sending it: the export keeps the plan as it stands
    assert connection.execute("UPDATE ops.hub_usage_state SET body = replace(body, '\"uncertain\"', '\"sending\"')"
                              " WHERE kind = 'plan' AND body LIKE '%uncertain%'").rowcount == 1
    report = _export(connection, live, tmp_path / "out")
    plan, = (tmp_path / "out" / "state" / "printers").glob("*/usage/settle-*.json")
    assert '"sending"' in plan.read_text(encoding="utf-8")
    for codes in ("I16 I15", "C10 C09", "I30", "O17 C35", "C29"):
        assert sum(report["stores"][codes]["rows"].values()) > 0, codes
    assert (tmp_path / "out" / "web" / "vapid.pem").read_text() == pem


def _native_writes(monkeypatch) -> None:
    """One record from each of several of the program's own writers, on a Hub that is on PostgreSQL."""
    from spoolwarden import alerts, event_sink, events, intake_history
    from spoolwarden import push_subscriptions, inventory_api_clients, pairing, station_requests, telemetry
    from spoolwarden.bridge import ams, last_print, registry
    from spoolwarden.plugins.environment_monitoring import observations
    from spoolwarden.profiles import lines
    from spoolwarden.telemetry_history import TelemetryHistory

    serial = filled_hub.SERIAL
    registry.upsert(registry.Printer(serial, name="Bench", model="X1C", ip="192.168.1.50", access_code="12345678",
                                     configured=True))
    ams.save_map(serial, ams.SlotMap(slots={"A1": {"ams_id": 0, "tray_id": 0, "global_id": 0}}, calibrated=True))
    last_print.LastPrint(serial).idle()    # the note of the printer's last print
    with lines.locked():
        lines.save({"acme-pla": lines.Line("acme-pla", "Acme", "PLA", "PLA", None, "none", "P0a1b2c3",
                                           "2026-01-02T03:04:05Z", [1])})
    inventory_api_clients.save(inventory_api_clients.ClientList(None, (
        inventory_api_clients.Client("192.168.1.40", "Label tool", "read-write"),)))
    pairing.make_cert("swhost", [], config.paths().etc)
    pairing.redeem_code(pairing.issue("phone").code)
    station_requests.ask("a" * 64, station_requests.commitment("b" * 64), "bench", "10.0.0.9")
    station_requests.reveal("a" * 64, "b" * 64)
    push_subscriptions.HubSubscriptions("device:web", None).add(
        {"endpoint": "https://fcm.googleapis.com/fcm/send/made-up",
         "keys": {"p256dh": "B" + "A" * 86, "auth": "A" * 22}, "lang": "de"})
    metric = observations.METRIC
    history = TelemetryHistory(telemetry.build_registry((telemetry.MetricSpec(metric, "%", 0, 100),)), capacity=1000)
    history.record_many([(metric, "station:station1", value % 100) for value in range(300)])
    alerts.save({})
    spool = {"id": 7, "registered": "2026-01-02T00:00:00+00:00", "filament": {"name": "PLA", "vendor": {"name": "Acme"}}}
    subject, data = event_sink.spool_event("spool.added", spool, 7)
    events.store().write("spool.added", subject, "hub", data)
    events.store().write("auth.denied", "hub", "hub")
    intake_history.record_save([{"values": {"vendor": "Acme", "name": "PLA", "material": "PLA"}, "spool_ids": [7],
                                 "filament_id": 1}], source="web", device="phone web app")


@posix
def test_what_the_program_writes_after_the_move_is_exported_and_converts_again(moved_pg, connection, second,
                                                                              tmp_path, monkeypatch):
    _native_writes(monkeypatch)
    first = tmp_path / "first"
    report = _export(connection, _empty_live(tmp_path), first)
    held = {codes for codes, found in report["stores"].items() if sum(found["rows"].values())}
    assert {"S04", "M03", "C01", "I06", "C13", "C15", "O16 C34", "O07 O08", "O14"} <= held, sorted(held)
    assert NOT_PROVEN and report["events"]["unchained"] >= 1 and report["events"]["only_in_native"] >= 1
    assert any("only in native/" in n for n in report["notes"])
    assert list((first / "state" / "printers").glob("*/usage/last-print.json"))
    events = b"".join(p.read_bytes() for p in (first / "state" / "events").glob("????-??.xml"))
    assert b'kind="spool.added"' in events and b"auth.denied" not in events
    _convert(second, rx.source_of(first))
    again = tmp_path / "again"
    _export(second, rx.source_of(first), again)
    assert _digests(again) == _digests(first)


def _cases() -> list:
    found = []
    for module in SOURCE_MODULES:
        for name, test in sorted(vars(module).items()):
            if name.startswith("test_"):
                wanted = tuple(inspect.signature(test).parameters)
                if set(wanted) & set(OWN_FIXTURES) and set(wanted) <= {*OWN_FIXTURES, "tmp_path", "monkeypatch",
                                                                       "no_library"}:
                    found.append(pytest.param(module, name, wanted, id=f"{module.__name__[-7:]}-{name}"))
    return found


@posix
@pytest.mark.parametrize("module,name,wanted", _cases())
def test_each_store_s_own_source_round_trips(module, name, wanted, connection, tmp_path, monkeypatch, request):
    """The files every adapter test makes (the last state it leaves) are converted, exported and read again: the
    export's own comparison with the database is the check."""
    (tmp_path / "made").mkdir()
    with monkeypatch.context() as scoped:       # the source's folders and stubs end with its making
        given = {"tmp_path": tmp_path / "made", "monkeypatch": scoped}
        for fixture in OWN_FIXTURES:
            if fixture in wanted:
                build = inspect.unwrap(getattr(module, fixture))
                given[fixture] = build(*(given[p] for p in inspect.signature(build).parameters))
        if "no_library" in wanted:
            request.getfixturevalue("no_library")
            given["no_library"] = None
        getattr(module, name)(**{p: given[p] for p in wanted})
    source = next(given[f] for f in OWN_FIXTURES if f in given)
    try:
        _convert(connection, source)
    except (ci.ImportStopped, core.Unreadable) as e:
        pytest.skip(f"this source stops a conversion: {e}")
    report = _export(connection, _empty_live(tmp_path), tmp_path / "out")
    assert set(report["stores"]) == {" ".join(a.codes) for a in import_registry.ADAPTERS}
    unproven = report["events"]["old_chain_unproven"]
    assert bool(unproven) == (name == SHORTENED) and report["events"]["unchained"] == 0
    if unproven:    # written as it is, and the report names it
        assert f"Events {unproven[0]}:" in report["notes"][0] and "cannot be proven" in report["notes"][0]
        month = b"".join(p.read_bytes() for p in (tmp_path / "out" / "state" / "events").glob("????-??.xml"))
        assert f'id="{unproven[0]}"'.encode() in month and b"i" * 997 + b"..." in month


@posix
def test_a_row_the_files_do_not_give_back_refuses_the_export(connection, tmp_path, monkeypatch):
    connection.execute("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch) VALUES (%s, 1, 1)",
                       (CUTOVER,))
    connection.execute("INSERT INTO devices.hub (singleton, hub_id) VALUES (true, %s)", ("0123456789abcdef" * 2,))
    monkeypatch.setitem(rx.WRITERS, ("C12",), lambda data, out: None)
    with pytest.raises(rx.ExportRefused, match="devices.hub"):
        _export(connection, _empty_live(tmp_path), tmp_path / "out")
    assert (tmp_path / "out" / rx.MARKER).exists()


@posix
def test_a_chain_broken_for_another_reason_stops_the_export(connection, tmp_path):
    connection.execute("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch) VALUES (%s, 1, 1)",
                       (CUTOVER,))
    connection.execute("INSERT INTO audit.event (id, stored_at, at, kind, severity, subject_type, subject_id,"
                       " subject_name, actor_type, actor_id, actor_name, security, value_names, value_values,"
                       " chain_version, prev_hash, hash) OVERRIDING SYSTEM VALUE VALUES (1, now(), date_trunc('second',"
                       " now()), 'auth.denied', 'warning', 'hub', '', '', 'hub', '', '', true, '{}', '{}', 1,"
                       " decode(repeat('00', 32), 'hex'), decode(repeat('11', 32), 'hex'))")
    with pytest.raises(rx.ExportRefused, match=r"id 1: the event fails its hash-chain check.*Nothing on this Hub"):
        _export(connection, _empty_live(tmp_path), tmp_path / "out")


@posix
def test_a_record_a_writer_cannot_write_is_refused_by_its_store(connection, tmp_path, monkeypatch):
    connection.execute("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch) VALUES (%s, 1, 1)",
                       (CUTOVER,))
    monkeypatch.setitem(rx.WRITERS, ("C12",), lambda data, out: {}["missing"])
    with pytest.raises(rx.ExportRefused, match=r"store C12 \(devices.hub\).*Nothing on this Hub"):
        _export(connection, _empty_live(tmp_path), tmp_path / "out")


# ---------------------------------------------------------------- as root, with the command's own backup

# root in a user and a mount namespace of this account
NAMESPACE = ("unshare", "--user", "--map-root-user", "--mount")


@posix
@pytest.mark.skipif(shutil.which("unshare") is None
                    or subprocess.run([*NAMESPACE, "true"], capture_output=True).returncode != 0,
                    reason="needs user namespaces")
def test_as_root_the_backup_is_encrypted_and_verified(moved_pg, pg_db, pg_cluster, tmp_path, monkeypatch):
    for name in ("state", "web", "inventory", "backups", "opt"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(config.paths().etc))
    for name in ("STATE", "WEB_STATE", "BACKUPS", "OPT"):
        monkeypatch.setenv(f"SPOOLWARDEN_{name}", str(tmp_path / name))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    config.save({**config.load(), "inventory_backend": "native"})     # as on a converted Hub
    (config.paths().etc / "backup_password").write_text("a made-up password\n", encoding="utf-8")
    here = Path(__file__).resolve().parent
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(here.parent), str(here),
                                                        os.environ.get("PYTHONPATH", "")])}
    done = subprocess.run([*NAMESPACE, sys.executable, str(here / "reverse_export_root_driver.py"),
                           str(dm.record_path()), pg_cluster.conninfo(dbname=pg_db, user="sw_owner"), str(tmp_path)],
                          env=env, capture_output=True, text=True, timeout=240)
    assert done.returncode == 0, done.stdout + done.stderr
    got = json.loads(next(x for x in done.stdout.splitlines() if x.startswith("RESULT "))[7:])
    assert got["backup"].endswith(".zip.enc") and not bytes.fromhex(got["start"]).startswith(b"PK")
    assert got["modes"] == [0o600] and got["owner"] == 0 and got["written"] == []


# ---------------------------------------------------------------- an unfinished export, and the report

@pytest.fixture
def small(connection, tmp_path):
    """A converted database with one record, and the Hub's (nearly empty) folders."""
    connection.execute("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch) VALUES (%s, 1, 1)",
                       (CUTOVER,))
    connection.execute("INSERT INTO devices.hub (singleton, hub_id) VALUES (true, %s)", ("0123456789abcdef" * 2,))
    live = _empty_live(tmp_path)
    (live.etc / "config.xml").write_bytes(b"<config/>")
    return SimpleNamespace(connection=connection, live=live, out=tmp_path / "out",
                           public=tmp_path / "keys" / "trust" / "export.pub")


@posix
@pytest.mark.parametrize("stop", ["backup", "write I01", "check", "native", "sign", "publish"])
def test_a_stop_at_any_step_leaves_an_unfinished_folder(small, monkeypatch, stop):
    def step(name):
        if name == stop:
            raise KeyboardInterrupt

    monkeypatch.setattr(rx, "_step", step)
    with pytest.raises(KeyboardInterrupt):
        _export(small.connection, small.live, small.out)
    assert (small.out / rx.MARKER).exists() and not (small.out / rx.REPORT).exists()
    with pytest.raises(rx.ExportRefused, match="not a finished export"):
        rx.check(small.out, small.public)
    monkeypatch.setattr(rx, "_step", lambda name: None)
    with pytest.raises(rx.ExportRefused, match="unfinished"):
        _export(small.connection, small.live, small.out)
    assert small.connection.execute("SELECT count(*) FROM devices.hub").fetchone()[0] == 1


@posix
def test_the_report_finds_every_change(small, tmp_path):
    report = _export(small.connection, small.live, small.out)
    out, public = small.out, small.public
    assert report["cutover_id"] == CUTOVER and report["files"]["etc/config.xml"]["mode"] is not None
    checked = rx.check(out, public, CUTOVER)
    assert checked == {**report, "age_seconds": checked["age_seconds"]} and 0 <= checked["age_seconds"] < 600
    assert rx.check(out, public, CUTOVER, small.connection)["written_since"] == []
    small.connection.execute("UPDATE devices.hub SET hub_id = %s", ("f" * 32,))
    assert rx.check(out, public, CUTOVER, small.connection)["written_since"] == ["devices.hub"]
    (out / rx.MARKER).write_bytes(b"")     # a stop between the report's rename and the end
    with pytest.raises(rx.ExportRefused, match="not a finished export"):
        rx.check(out, public)
    (out / rx.MARKER).unlink()
    with pytest.raises(rx.ExportRefused, match="another installation"):
        rx.check(out, public, "cut-other")
    config_file = out / "etc" / "config.xml"
    kept = config_file.read_bytes()
    config_file.write_bytes(kept.replace(b"config", b"confiG"))     # damaged: same size
    with pytest.raises(rx.ExportRefused, match="changed: etc/config.xml"):
        rx.check(out, public)
    config_file.unlink()
    with pytest.raises(rx.ExportRefused, match="missing: etc/config.xml"):
        rx.check(out, public)
    config_file.write_bytes(kept)
    (out / "state" / "more").write_bytes(b"x")
    with pytest.raises(rx.ExportRefused, match="added: state/more"):
        rx.check(out, public)
    (out / "state" / "more").unlink()
    os.symlink("/etc/hostname", out / "state" / "link")
    with pytest.raises(rx.ExportRefused, match="added: state/link"):
        rx.check(out, public)
    (out / "state" / "link").unlink()
    rx.signing_key(tmp_path / "other.key", tmp_path / "other.pub")
    with pytest.raises(rx.ExportRefused, match="signature"):
        rx.check(out, tmp_path / "other.pub")
    body = (out / rx.REPORT).read_bytes()
    (out / rx.REPORT).write_bytes(body.replace(CUTOVER.encode(), b"cut-other"))
    with pytest.raises(rx.ExportRefused, match="signature"):
        rx.check(out, public)


@posix
def test_the_key_is_made_once_and_the_private_half_is_root_s(tmp_path):
    private, public = tmp_path / "export.key", tmp_path / "trust" / "export.pub"
    rx.signing_key(private, public)
    first = private.read_bytes(), public.read_bytes()
    rx.signing_key(private, public)
    assert (private.read_bytes(), public.read_bytes()) == first
    assert stat.S_IMODE(private.stat().st_mode) == 0o600 and stat.S_IMODE(public.stat().st_mode) == 0o644


def test_the_trusted_key_is_outside_every_purge_root():
    public = rx.public_path().as_posix()
    kit = hostlayout.HUB_USER       # the folder name the install uses under each root
    for root in (f"/etc/{kit}", f"/var/lib/{kit}", f"/var/backups/{kit}", "/etc/spoolwarden-authority",
                 f"/opt/{kit}"):
        assert not public.startswith(root)


@posix
def test_the_target_must_be_new_or_empty_and_private(tmp_path):
    me = os.getuid()
    own = tmp_path / "own"
    assert rx.target(own, (), me) == own
    own.mkdir(mode=0o700)
    assert rx.target(own, (), me) == own
    (own / "file").write_bytes(b"x")
    with pytest.raises(rx.ExportRefused, match="not empty"):
        rx.target(own, (), me)
    (own / "file").unlink()
    own.chmod(0o750)
    with pytest.raises(rx.ExportRefused, match="alone"):
        rx.target(own, (), me)
    own.chmod(0o700)
    with pytest.raises(rx.ExportRefused, match="program's own"):
        rx.target(own / "below", (own,), me)
    with pytest.raises(rx.ExportRefused, match="program's own"):
        rx.target(tmp_path, (own,), me)
    os.symlink(own, tmp_path / "link")
    with pytest.raises(rx.ExportRefused, match="link"):
        rx.target(tmp_path / "link", (), me)
    with pytest.raises(rx.ExportRefused, match="not there"):
        rx.target(tmp_path / "none" / "below", (), me)
    own.chmod(0o777)
    with pytest.raises(rx.ExportRefused, match="another user can change"):
        rx.target(own / "below", (), me)


@posix
def test_too_little_space_is_said_before_anything_is_written(small, monkeypatch):
    monkeypatch.setattr(rx.shutil, "disk_usage", lambda path: SimpleNamespace(free=1))
    with pytest.raises(rx.ExportRefused, match="free space"):
        _export(small.connection, small.live, small.out)
    assert not small.out.exists()


# ---------------------------------------------------------------- the command

@pytest.fixture
def command(tmp_path, monkeypatch):
    """The command with systemd, the database and the export replaced; `seen` is what happened, in order."""
    seen: list[str] = []
    mode = SimpleNamespace(mode=dm.ENTERPRISE_PG, ok=True, record=SimpleNamespace(cutover_id=CUTOVER))
    monkeypatch.setattr(cmd_datastore, "_require_root", lambda: True)
    monkeypatch.setattr(dm, "read_mode", lambda path=None: mode)
    running = {dm.freeze_units()[0]}        # the one unit that runs before the command
    monkeypatch.setattr(conversion_freeze, "_is_active", lambda unit: unit in running)

    def systemctl(command):
        seen.append(f"{command[1]} {command[2]}")
        (running.discard if command[1] == "stop" else running.add)(command[2])

    monkeypatch.setattr(conversion_freeze, "_systemctl", systemctl)
    monkeypatch.setattr(rx, "target", lambda folder, *a: folder)
    monkeypatch.setattr(backup_policy, "read_password", lambda: "a backup password")
    monkeypatch.setattr(admin_ops, "open_owner_connection",
                        lambda: SimpleNamespace(close=lambda: seen.append("closed"), autocommit=False))

    def export(folder, connection, live, **kw):
        seen.append("export")
        return {"files": {}, "notes": ["a note of the report"]}

    monkeypatch.setattr(rx, "export", export)
    args = SimpleNamespace(DIR=str(tmp_path / "out"), check=False)
    return SimpleNamespace(run=lambda: cmd_datastore._handle_export_legacy(args), seen=seen, mode=mode,
                           running=running, args=args)


@windows_lock  # the Windows Hub refuses the transition lock
def test_the_command_says_what_it_writes_stops_the_hub_and_starts_it_again(command, capsys):
    unit = next(iter(command.running))
    assert command.run() == 0
    assert command.seen.index(f"stop {unit}") < command.seen.index("export") < command.seen.index(f"start {unit}")
    assert [s for s in command.seen if s.startswith("start ")] == [f"start {unit}"]
    said = capsys.readouterr().out
    assert "clear files" in said and "a note of the report" in said


@windows_lock  # the Windows Hub refuses the transition lock
def test_a_failed_export_starts_the_hub_again(command, monkeypatch, capsys):
    def broken(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(rx, "export", broken)
    unit = next(iter(command.running))
    assert command.run() == 1
    assert unit in command.running and "disk full" in capsys.readouterr().err


def test_a_hub_that_is_not_converted_is_left_alone(command):
    command.mode.mode = dm.LEGACY_SPLIT
    assert command.run() == 1
    assert command.seen == []


def test_a_running_job_refuses_before_any_stop(command):
    command.running.add(conversion_freeze._JOBS[0])
    assert command.run() == 1
    assert command.seen == []


def test_check_uses_the_installation_s_cutover_id(command, monkeypatch, capsys):
    asked = {}

    def check(folder, public=None, cutover_id=None, connection=None):
        asked["cutover"], asked["database"] = cutover_id, connection is not None
        return {"files": {}, "written_at": "now", "age_seconds": 7200, "written_since": ["devices.hub"]}

    monkeypatch.setattr(rx, "check", check)
    command.args.check = True
    assert command.run() == 0 and asked == {"cutover": CUTOVER, "database": True} and command.seen == ["closed"]
    said = capsys.readouterr().out
    assert "(2 hours ago)" in said and "written since. Changed tables: devices.hub" in said


def test_the_backup_is_verified_decrypted(tmp_path, monkeypatch):
    from spoolwarden import backup_io as bio
    from spoolwarden.backup import archive, policy, verifier

    made = tmp_path / "made.zip.enc"
    calls = []
    monkeypatch.setattr(archive, "create", lambda dest, **kw: calls.append(kw) or made)
    monkeypatch.setattr(policy, "read_password", lambda: "password")
    monkeypatch.setattr(bio, "decrypt_file", lambda src, dst, password: calls.append((src, password)))

    def verify(path, *, with_host_files=False):
        calls.append(with_host_files)
        raise ValueError("damaged")

    monkeypatch.setattr(verifier, "verify", verify)
    with pytest.raises(ValueError, match="damaged"):
        cmd_datastore._export_backup(tmp_path)
    assert calls == [{"database": True, "actor": "cli"}, (made, "password"), True]
    assert list(tmp_path.iterdir()) == []
