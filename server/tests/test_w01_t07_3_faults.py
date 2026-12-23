"""T07-3, third round (D719): one direct case for each fault the review of the export back to local files found. The
records are written by the product's own writers on a converted Hub, then exported."""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import config, datastore_mode as dm, inventory_identity, pairing
from spoolwarden.bridge import settlement, usage, usage_ledger
from spoolwarden.enterprise import users
from spoolwarden.enterprise.store import drill, import_registry, reverse_export as rx, reverse_export_writers
from spoolwarden.enterprise.store.repos import siem as siem_repo
from spoolwarden.enterprise.store.types import DrillResult
from spoolwarden.import_adapters import core
from spoolwarden.inventory import outbox
from spoolwarden.inventory_client import InventoryError
from spoolwarden.inventory_identity import authority_id, observation
from spoolwarden.inventory_port import inventory_provider
from spoolwarden.plugins.environment_monitoring import manual, observations, policies
from test_enterprise_pg_artifact_store import _reserve, uploaders  # noqa: F401  (fixture)
from test_w01_conv_intake import (  # noqa: F401  (fixtures)
    CASES as SAVE_CASES, _doors, _saved_before, _start, convertible, routes,
)
from test_print_management_uploads import _LINUX_INTAKE
from test_w01_t06_8_credit import GRAMS, SERIAL, Hub
from test_w01_t03_4 import pg  # noqa: F401  (fixture)
from test_w01_t03_6 import DATASET, _plan as _settling, _restart, service  # noqa: F401  (fixtures)
from test_w01_t06_8_usage import FIXTURES, _plan, _row
from test_w01_t07_3 import (  # noqa: F401  (fixtures)
    CUTOVER, _convert, _empty_live, _export, command, connection, posix, second,
)

def _dry(scope: str) -> None:
    """One drying session and one material threshold of `scope`, written as the Hub's page writes them."""
    inventory_identity.rotate(config.load())           # a kept inventory generation, as a converted Hub holds one
    authority = authority_id(config.load())
    manual.start(manual.path_for(scope, authority), str(uuid.uuid4()),
                 manual.properties({"spool_ids": [1], "temperature_kind": "setpoint", "temperature_c": 48}))
    policies.change(policies.path_for(scope, authority), {"revision": 0, "action": "threshold", "material": "PLA",
                                                          "source": "maker", "warn_rh": 50, "clear_rh": 40})


def _live(hub: Hub) -> core.Source:
    """The converted Hub's folders, Enterprise on as on a real one (the helper switched it off for the conversion)."""
    cfg = config.load()
    config.save({**cfg, "modules": {**cfg["modules"], "enterprise": True}})
    paths = config.paths()
    return core.Source(paths.etc, paths.state, paths.web, hub.source.inventory, paths.backups)


def _native(folder: Path, table: str) -> dict:
    return json.loads((folder / "native" / f"{table}.json").read_text(encoding="utf-8"))


def _cutover(connection) -> None:
    if not connection.execute("SELECT 1 FROM sw_meta.datastore_singleton").fetchone():
        connection.execute("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch) VALUES (%s, 1, 1)",
                           (CUTOVER,))


# ---------------------------------------------------------------- 1 and 9: prints and credits

@posix
@pytest.mark.parametrize("fixture", FIXTURES)
def test_prints_settled_and_sent_after_the_move_do_not_stop_the_export(fixture, request, connection, second, tmp_path,
                                                                        monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", "A" * 43 + "=")    # one key for the import and the Hub after it
    hub = Hub(request, fixture)
    owed, owed_print = uuid.uuid4().hex, uuid.uuid4().hex     # deducted before the move, its event not out yet
    row = _row(owed, owed_print, "confirmed", 1)
    row["entry"]["at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    row.update(logged=True, published=False)
    usage._write_line(SERIAL, row["entry"])
    settlement._save(SERIAL, _plan(owed_print, row))
    hub.convert(connection)
    new_print = uuid.uuid4().hex                              # a print that ends after the move
    settlement.recover(hub.sm)
    seen = observation(inventory_provider(hub.sm).get_spool(1))
    plan = {"v": settlement.VERSION, "print_id": new_print, "serial": SERIAL, "job": "cube", "outcome": "finished",
            "pct": 100.0, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "run": None,
            "printer_name": "Bench"}
    settlement.working(plan)
    settlement.make_row(plan, {"at": plan["at"], "job": "cube", "grams": GRAMS, "spool_id": 1, "slot": "A1",
                               "observe": False, "outcome": "finished",
                               **{k: seen[k] for k in ("inventory_authority", "spool_registered")}},
                        send=True, used_before=hub.used(), material="PLA")
    try:
        settlement.run_plan(SERIAL, plan, hub.sm)
    finally:
        settlement.finished(plan)
    assert connection.execute("SELECT count(*) FROM ops.hub_usage_state WHERE kind = 'plan'").fetchone()[0] == 0
    first = tmp_path / "first"
    _export(connection, _live(hub), first)
    plans = {p.name for p in first.glob(f"state/printers/{SERIAL}/usage/settle-*.json")}
    assert {f"settle-{owed_print}.json", f"settle-{new_print}.json"} <= plans
    assert rx._files_settings(first / "etc")["modules"]["enterprise"] is False
    # a rebuilt plan is in no row of its own: a writer that changes an amount in it is caught against the ledger
    real = reverse_export_writers._plan_row
    for number, wrong in enumerate((lambda row: {**row, "used_before": (row["used_before"] or 0) + 1},
                                    lambda row: {**row, "entry": {**row["entry"], "grams": row["entry"]["grams"] + 1}})):
        monkeypatch.setattr(reverse_export_writers, "_plan_row", lambda row, wrong=wrong: wrong(real(row)))
        with pytest.raises(rx.ExportRefused, match="another amount"):
            _export(connection, _live(hub), tmp_path / f"wrong{number}")
    monkeypatch.setattr(reverse_export_writers, "_plan_row", real)
    _convert(second, rx.source_of(first))


@posix
@pytest.mark.parametrize("fixture", FIXTURES)
def test_a_refused_undo_goes_out_with_the_identity_that_a_repeat_is_compared_with(fixture, request, connection,
                                                                                 tmp_path, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", "A" * 43 + "=")
    hub = Hub(request, fixture)
    entry = hub.entry()
    hub.interrupted(entry["id"], "page", "refused")
    hub.convert(connection)
    first = tmp_path / "first"
    _export(connection, _live(hub), first)
    credit = json.loads((first / f"state/printers/{SERIAL}/usage/credit-{entry['id']}.json").read_text())
    want = {k: entry[k] for k in ("inventory_authority", "spool_registered", "spool_id", "grams")}
    assert credit == {"state": "refused", "identity": want}


@posix
def test_a_resent_deduction_of_an_unfinished_plan_does_not_stop_the_export(service, pg_role_conn, connection,
                                                                          monkeypatch, tmp_path):
    plan = _settling((3.0, True), (2.0, True), (None, False))
    real, calls = usage_ledger.debit, []

    def stop_after_first(printer, entry, **kw):
        calls.append(entry["id"])
        if len(calls) == 2:
            raise InventoryError("the Hub stopped", status=None, unsure=True)
        return real(printer, entry, **kw)

    monkeypatch.setattr(usage_ledger, "debit", stop_after_first)
    try:
        settlement.run_plan(plan["serial"], plan, None)
    finally:
        settlement.finished(plan)
    monkeypatch.setattr(usage_ledger, "debit", real)
    _restart()
    assert outbox.resend_pending(DATASET) == 1       # the ledger has it; the kept plan still calls it uncertain
    _cutover(connection)
    _export(connection, _empty_live(tmp_path), tmp_path / "out")
    written = json.loads(next((tmp_path / "out/state/printers").glob("*/usage/settle-*.json")).read_text())
    assert [r["state"] for r in written["rows"]].count("confirmed") == 2
    real = reverse_export_writers._caught_up

    def another_amount(body, printer, ledger):
        caught = json.loads(real(body, printer, ledger))
        caught["rows"][0]["entry"]["grams"] += 1
        return json.dumps(caught)

    monkeypatch.setattr(reverse_export_writers, "_caught_up", another_amount)
    with pytest.raises(rx.ExportRefused, match="another amount"):
        _export(connection, _empty_live(tmp_path), tmp_path / "wrong")


# ---------------------------------------------------------------- a signed-in user's own environment records

@posix
def test_a_users_own_drying_and_policy_files_do_not_stop_the_export(moved_pg, connection, tmp_path):
    _dry("user:usr_one")                              # no sensor is bound to this scope
    _cutover(connection)
    report = _export(connection, _empty_live(tmp_path), tmp_path / "out")
    assert len(list((tmp_path / "out/state/environment").glob("*/*.json"))) == 2
    assert any("2 drying or environment policy files" in note for note in report["notes"])


# ---------------------------------------------------------------- the finished saves of before the move

_SAVES = ("SELECT save_id, request_digest, spool_id, spool_registered, link_state, pending_uid, keep_sealed"
          " FROM inventory.save_intent WHERE producer = 'import' ORDER BY save_id")    # a converted save, as kept


@posix
def test_saves_that_ended_before_the_move_come_back_as_they_were(routes, request, tmp_path, monkeypatch):
    hub, live, sm, move, _ = routes
    doors = _doors(sm)
    for number, (case, kinds) in enumerate(SAVE_CASES.items()):
        _saved_before(hub, doors[kinds[0]], case, number, monkeypatch)
    _start(live, move, tmp_path)
    connection = request.getfixturevalue("connection")     # opened after the conversion, which needs the owner's login
    before = connection.execute(_SAVES).fetchall()
    assert any(row[2] == 0 for row in before) and any(row[2] for row in before)    # ended ones and saved spools
    _export(connection, live, tmp_path / "out")
    second = request.getfixturevalue("second")
    _convert(second, rx.source_of(tmp_path / "out"))
    assert second.execute(_SAVES).fetchall() == before


# ---------------------------------------------------------------- 3: print files

@posix
@_LINUX_INTAKE
def test_print_files_in_pieces_and_an_unfinished_upload_do_not_stop_the_export(uploaders, moved_pg, connection,
                                                                               tmp_path):
    from spoolwarden.plugins.print_management import artifact_store as intake

    _, alice, _ = uploaders
    data = b"; fixture\n; second line\n"
    ident = _reserve(alice, data)
    intake.append(alice, ident, offset=0, data=data[:11])     # two pieces, not the program's 1 MiB
    intake.append(alice, ident, offset=11, data=data[11:])
    assert intake.finalize(alice, ident)["state"] == "finalized"
    open_one = _reserve(alice, data + b"; more\n")            # still open: its sweep time is -infinity
    _cutover(connection)
    first = tmp_path / "first"
    report = _export(connection, _empty_live(tmp_path), first)
    assert (first / "state/production/artifacts" / hashlib.sha256(data).hexdigest()).read_bytes() == data
    assert report["stores"]["O40"]["rows"]["production.artifact_chunk"] == 2
    sessions = {r["upload_id"]: r for r in _native(first, "production.upload_session")["rows"]}
    assert sessions[str(open_one)]["next_sweep"] == "-infinity"


# ---------------------------------------------------------------- 4: records whose times or targets once refused

@posix
def test_the_records_of_a_drill_a_sensor_drying_and_one_siem_target_are_exported(moved_pg, connection, tmp_path,
                                                                                 monkeypatch):
    monkeypatch.setattr(observations, "_still_a_station", lambda device: lambda *a, **k: None)    # no paired station
    at = datetime.now(timezone.utc).replace(microsecond=123456)
    drill._save_last_result(DrillResult(ok=True, at=at, duration_s=1.5, failures_in_a_row=0, reason="",
                                        removed_by_never_wider={}))
    observations.enroll("b" * 32, "workshop", {"model": "AHT20", "location": "dry box", "firmware": "1.0",
                                          "reference": "cal-1", "revision": 0, "calibrated_at": "2026-01-01",
                                          "min_c": 0, "max_c": 60, "min_rh": 0, "max_rh": 100}, {"b" * 32})
    _dry("workshop")
    with moved_pg["service"].write.task("siem") as tx:        # syslog is the only target
        siem_repo.update_target(tx, "syslog", last_id=0, failures=0, gaps=0, anchored_at=None, anchor_event_id=None,
                                retry_at=None, stuck_id=None, stuck_n=0, last_error="")
    _cutover(connection)
    report = _export(connection, _empty_live(tmp_path), tmp_path / "out")
    for codes, table in (("E13a", "ops.drill_result"), ("O10", "monitoring.sensor_binding"),
                         ("O12", "monitoring.drying_session"), ("O13", "monitoring.environment_policy"),
                         ("O04b", "audit.siem_target")):
        assert report["stores"][codes]["rows"][table] >= 1 or table == "audit.siem_target", table
    assert b".123456" in (tmp_path / "out/etc/enterprise/last-drill.xml").read_bytes()


# ---------------------------------------------------------------- 2: the settings

@posix
def test_config_xml_holds_the_settings_saved_after_the_move(moved_pg, connection, tmp_path):
    cfg = config.load()
    cfg["server_name"] = "after-the-move"
    cfg["web"] = {**cfg["web"], "lan": ["192.0.2.0/24"], "public_url": "https://hub.example.test"}
    config.save(cfg)
    assert (config.paths().etc / config.SPLIT_MARKER).exists()
    _cutover(connection)
    live = core.Source(config.paths().etc, *(_empty_live(tmp_path).state.parent / n for n in rx.ROOTS[1:]))
    first = tmp_path / "first"
    _export(connection, live, first)
    held = rx._files_settings(first / "etc")
    assert held["server_name"] == "after-the-move"
    assert held["web"]["lan"] == ["192.0.2.0/24"] and held["web"]["public_url"] == "https://hub.example.test"
    assert not (first / "etc" / config.SPLIT_MARKER).exists()
    body = (first / "etc" / "config.xml").read_bytes()
    assert b"after-the-move" in body


@posix
def test_settings_that_the_files_do_not_give_back_refuse_the_export(moved_pg, connection, tmp_path, monkeypatch):
    config.save({**config.load(), "server_name": "after-the-move"})
    _cutover(connection)
    monkeypatch.setattr(rx, "_settings", lambda source, out, settings: None)    # nothing is written
    with pytest.raises(rx.ExportRefused, match="settings in etc/config.xml"):
        _export(connection, _empty_live(tmp_path), tmp_path / "out")


# ---------------------------------------------------------------- 5: what native/ may hold

@posix
def test_every_column_of_the_schema_is_classified(moved_pg, connection):
    found = rx.columns_of(connection)
    for table, names in found.items():
        allowed, withheld = rx.ALLOWED.get(table, ()), rx.WITHHELD.get(table, {})
        assert not set(allowed) & set(withheld), table
        assert sorted(set(names)) == sorted({*allowed, *withheld}), f"classify the columns of {table}"
    assert not (set(rx.ALLOWED) | set(rx.WITHHELD)) - set(found), "a classified table the schema does not have"


@posix
def test_native_holds_no_password_hash_and_no_session_key(moved_pg, connection, tmp_path):
    users.create_user("export-user", "operator", password="An Export Test Password 1!")
    _cutover(connection)
    held = [connection.execute("SELECT phc FROM identity.credential_password").fetchone()[0]]
    held += [bytes(v).hex() for v in connection.execute("SELECT ikey, okey FROM ctx.key").fetchone()]
    _export(connection, _empty_live(tmp_path), tmp_path / "out")
    native = b"".join(p.read_bytes() for p in (tmp_path / "out" / "native").iterdir())
    assert all(value.encode() not in native for value in held) and b"export-user" in native
    assert _native(tmp_path / "out", "identity.credential_password")["omitted_columns"] == ["phc"]


# ---------------------------------------------------------------- 6: the folder

@posix
def test_a_folder_made_by_another_between_the_look_and_the_start_is_refused(connection, tmp_path, monkeypatch):
    _cutover(connection)
    real = rx.needed_bytes

    def made_meanwhile(*args):
        (tmp_path / "out").mkdir(mode=0o700)
        return real(*args)

    monkeypatch.setattr(rx, "needed_bytes", made_meanwhile)
    with pytest.raises(rx.ExportRefused, match="made by another"):
        _export(connection, _empty_live(tmp_path), tmp_path / "out")
    assert not list((tmp_path / "out").iterdir())


@posix
@pytest.mark.parametrize("change", ["opened to others", "a link"])
def test_a_folder_changed_between_the_look_and_the_start_is_refused(connection, tmp_path, monkeypatch, change):
    _cutover(connection)
    (tmp_path / "out").mkdir(mode=0o700)
    (tmp_path / "elsewhere").mkdir(mode=0o700)
    real = rx.needed_bytes

    def changed(*args):
        if change == "a link":
            (tmp_path / "out").rmdir()
            os.symlink(tmp_path / "elsewhere", tmp_path / "out")
        else:
            (tmp_path / "out").chmod(0o777)
        return real(*args)

    monkeypatch.setattr(rx, "needed_bytes", changed)
    with pytest.raises((rx.ExportRefused, OSError)):
        _export(connection, _empty_live(tmp_path), tmp_path / "out")
    assert not list((tmp_path / "elsewhere").iterdir())


@posix
def test_a_folder_given_to_another_account_between_the_look_and_the_start_is_refused(connection, tmp_path,
                                                                                    monkeypatch):
    if os.geteuid() != 0:
        pytest.skip("another account's folder can be made only as root (run in a user namespace)")
    _cutover(connection)
    (tmp_path / "out").mkdir(mode=0o700)
    real = rx.needed_bytes

    def given_away(*args):
        os.chown(tmp_path / "out", 1234, 1234)
        return real(*args)

    monkeypatch.setattr(rx, "needed_bytes", given_away)
    with pytest.raises(rx.ExportRefused):
        _export(connection, _empty_live(tmp_path), tmp_path / "out", owner=0)
    assert not list((tmp_path / "out").iterdir())


# ---------------------------------------------------------------- 7: the Hub comes back

@posix
@pytest.mark.parametrize("number", ["SIGHUP", "SIGTERM"])
def test_a_lost_terminal_or_a_kill_starts_the_hub_again(command, monkeypatch, capsys, number):
    def stopped(*a, **kw):
        os.kill(os.getpid(), getattr(signal, number))
        raise AssertionError("the signal was not handled")

    unit = next(iter(command.running))
    monkeypatch.setattr(rx, "export", stopped)
    before = signal.getsignal(getattr(signal, number))
    assert command.run() == 1
    assert unit in command.running and f"stopped by {number}" in capsys.readouterr().err
    assert signal.getsignal(getattr(signal, number)) == before


@posix
def test_a_unit_that_stays_down_is_named_and_the_command_fails(command, monkeypatch, capsys):
    from spoolwarden.enterprise.store import conversion_freeze

    unit = next(iter(command.running))
    real = conversion_freeze._systemctl
    monkeypatch.setattr(conversion_freeze, "_systemctl", lambda cmd: None if cmd[1] == "start" else real(cmd))
    assert command.run() == 1
    said = " ".join(capsys.readouterr().err.split())
    assert f"did not start again, start them by hand: {unit}" in said


@posix
def test_a_missing_backup_password_is_said_before_the_hub_stops(command, monkeypatch, capsys):
    from spoolwarden.backup import policy

    monkeypatch.setattr(policy, "read_password", lambda: None)
    assert command.run() == 1
    assert command.seen == [] and "backup password" in capsys.readouterr().err


# ---------------------------------------------------------------- 6 of D719: what is left out, said

@posix
def test_the_command_and_the_report_say_what_the_local_files_do_not_hold(connection, tmp_path):
    _cutover(connection)
    report = _export(connection, _empty_live(tmp_path), tmp_path / "out")
    said = " ".join(report["notes"])
    for words in ("saves made after the move", "users and roles", "policy", "production records", "inventory receipts",
                  "sealed Enterprise settings", "password hashes"):
        assert words in said, words
    assert report["not_carried"]["only in native/"] == rx.ONLY_IN_NATIVE
    assert report["not_carried"]["in no file"] == rx.IN_NO_FILE


# ---------------------------------------------------------------- 8: the signing key

@posix
def test_a_key_write_that_fails_leaves_nothing_under_the_key_s_name(tmp_path, monkeypatch):
    private, public = tmp_path / "export.key", tmp_path / "trust" / "export.pub"

    def full(fd):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "fsync", full)
        with pytest.raises(OSError):
            rx.signing_key(private, public)
    assert list(tmp_path.iterdir()) == []
    rx.signing_key(private, public)
    assert len(private.read_bytes()) == 32


# ---------------------------------------------------------------- 7 of D719: memory

_PEAK = """
import resource, sys
from pathlib import Path
import psycopg
from spoolwarden.import_adapters import core
from spoolwarden.enterprise.store import reverse_export as rx
conninfo, top = sys.argv[1], Path(sys.argv[2])
live = core.Source(*(top / "live" / n for n in rx.ROOTS))
for n in rx.ROOTS:
    (top / "live" / n).mkdir(parents=True)
def backup(folder):
    (folder / "b").write_bytes(b"b")
    return folder / "b"
with psycopg.connect(conninfo, autocommit=True) as con:
    rx.export(top / "out", con, live, backup=backup, private=top / "k", public=top / "t" / "k.pub", forbidden=(),
              owner=__import__("os").getuid(), say=lambda text: None)
    rx.check(top / "out", top / "t" / "k.pub", connection=con)
print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)
"""                             # exports and checks in a process of its own and prints its peak memory in MB


@posix
def test_peak_memory_does_not_grow_with_the_print_files(connection, pg_db, pg_cluster, tmp_path):
    _cutover(connection)

    def peak(name: str) -> int:
        top = tmp_path / name
        top.mkdir(mode=0o700)
        done = subprocess.run([sys.executable, "-c", _PEAK, pg_cluster.conninfo(dbname=pg_db, user="sw_owner"),
                               str(top)], capture_output=True, text=True, timeout=600,
                              env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
        assert done.returncode == 0, done.stderr[-2000:]
        return int(done.stdout.split()[-1])

    without = peak("without")
    size, piece = 128, 1024 * 1024
    whole = hashlib.sha256()
    for n in range(size):
        whole.update(bytes([n]) * piece)
    digest = whole.hexdigest()
    with connection.transaction():
        connection.execute("INSERT INTO production.artifact_blob (digest, byte_length, chunk_count) VALUES (%s, %s, %s)",
                           (digest, size * piece, size))
        for n in range(size):
            part = bytes([n]) * piece
            connection.execute("INSERT INTO production.artifact_chunk (digest, seq, data, chunk_sha256)"
                               " VALUES (%s, %s, %s, %s)", (digest, n, part, hashlib.sha256(part).hexdigest()))
    with_file = peak("with")
    assert with_file - without < 64, f"{without} MB without, {with_file} MB with a {size} MiB file"


# ---------------------------------------------------------------- every compared table: a case here, or the reason

CASES = {      # compared table -> the test of this file that writes its row through the product and exports it
    "inventory.save_intent": "test_saves_that_ended_before_the_move_come_back_as_they_were",
    "inventory.usage_entry": "test_a_resent_deduction_of_an_unfinished_plan_does_not_stop_the_export",
    "monitoring.drying_session": "test_a_users_own_drying_and_policy_files_do_not_stop_the_export",
    "monitoring.environment_policy": "test_a_users_own_drying_and_policy_files_do_not_stop_the_export",
    "monitoring.sensor_binding": "test_the_records_of_a_drill_a_sensor_drying_and_one_siem_target_are_exported",
    "ops.drill_result": "test_the_records_of_a_drill_a_sensor_drying_and_one_siem_target_are_exported",
    "ops.hub_usage_state": "test_prints_settled_and_sent_after_the_move_do_not_stop_the_export",
    "production.artifact_blob": "test_print_files_in_pieces_and_an_unfinished_upload_do_not_stop_the_export",
    "production.artifact_chunk": "test_print_files_in_pieces_and_an_unfinished_upload_do_not_stop_the_export",
}
PROBED = {     # no case of its own: the one-time export after every PostgreSQL test (2026-12-23) passed with its row,
               # which the first test file that left one is named for
    "test_datastore_conn.py": "ops.inventory_selection",
    "test_datastore_pool_epoch_recovery.py": "devices.hub ops.storage_layout",
    "test_enterprise_a1_alarm_state.py": "audit.chain_head audit.condition",
    "test_enterprise_rc1_audit_capture.py": "audit.siem_target",
    "test_moved_store.py": "printer.manual_map_offer",
    "test_t04_6_a.py": "profiles.line profiles.line_invalid profiles.live_meta",
    "test_w01_t03_4.py": "inventory.rating_v1 inventory.tare_v1",
    "test_w01_t03_5.py": "inventory.field",
    "test_w01_t03_6b.py": "inventory.filament inventory.spool",
    "test_w01_t04_4_b.py": ("monitoring.battery_state monitoring.observation_cursor monitoring.observation_day "
        "monitoring.projection_evidence"),
    "test_w01_t04_4_c.py": ("monitoring.alert_schedule monitoring.alert_settings printer.care_entry "
        "printer.care_meter_reading printer.care_record printer.observed_interval "
        "printer.observed_total"),
    "test_w01_t04_5_pm.py": "delivery.pm_webhook_delivery delivery.pm_webhook_dropped delivery.pm_webhook_subscription",
    "test_w01_t04_5_share.py": "intake.history_record",
    "test_w01_t04_5_webhooks.py": "delivery.webhook_delivery delivery.webhook_rule ops.sealed_secret",
    "test_w01_t04_8_a.py": "intake.history_photo intake.order_line intake.read_stamp",
    "test_w01_t04_8_c.py": "ops.hub_document",
    "test_w01_t04_8b_rework3.py": "inventory.vendor",
    "test_w01_t05_3.py": ("devices.endpoint_pin devices.paired_device devices.station_request ops.digest_schedule "
        "printer.registry profiles.document profiles.live_file"),
    "test_w01_t05_4.py": "ops.rule_cursor ops.rule_intent profiles.library_local_entry",
    "test_w01_t06_5b.py": "ops.inventory_preference",
    "test_w01_t06_8_chain.py": ("audit.event ops.api_client_list ops.equivalence_policy ops.follow_queue ops.price_currency "
        "ops.recall_list ops.shopping_policy"),
    "test_w01_t07_3.py": ("audit.chain_start delivery.pm_webhook_egress delivery.pm_webhook_seen "
        "delivery.push_subscription delivery.share_state devices.connector_client "
        "devices.connector_token devices.overview_layout devices.pc_sync_binding "
        "devices.reader_config devices.reader_seen devices.reader_token devices.reader_token_counter "
        "intake.failed_read intake.failed_read_photo intake.pending_read intake.pending_read_photo "
        "inventory.import_report inventory.setting monitoring.sample "
        "ops.assurance_sample ops.assurance_setting ops.command_barrier ops.health_acknowledged "
        "ops.maintenance_attempt ops.printer_maintenance_publication ops.printer_maintenance_request "
        "ops.printer_maintenance_status printer.klipper_detection printer.klipper_slot_map "
        "printer.mapping_status printer.slot_map printer.slot_rename_intent printer.slot_snapshot "
        "profiles.build profiles.build_file profiles.build_held profiles.library_control "
        "profiles.library_entry profiles.library_version profiles.live_system_file"),
}
UNREACHED = {  # no export has had a row of it: why
    "devices.pairing_invite": "no passing test leaves a row of it",
    "devices.pairing_spent_code": "no passing test leaves a row of it",
}


def test_every_compared_table_has_a_case_or_a_reason():
    compared = {t for a in import_registry.ADAPTERS for t in a.tables}
    probed = {t for tables in PROBED.values() for t in tables.split()}
    named = [*CASES, *probed, *UNREACHED]
    assert len(named) == len(set(named)), "a table is on two lists"
    assert set(named) == compared, f"no case and no reason: {sorted(compared ^ set(named))}"
    assert all(callable(globals().get(name)) for name in CASES.values())


# ---------------------------------------------------------------- what the report says of the hashes of tokens

_TOKEN_ROWS = (     # one row for each kind of token the Hub keeps a hash of and no writer of the program made above
    "INSERT INTO devices.pc_sync_binding (session_hash, verified_at) VALUES (repeat('1', 64), now())",
    "INSERT INTO devices.reader_token_counter (singleton, next_id) VALUES (true, 2) ON CONFLICT (singleton) DO NOTHING",
    "INSERT INTO devices.reader_token (token_id, name, token_sha256, created_at)"
    " VALUES ('r1', 'Door', repeat('2', 64), '2026-01-02T03:04:05Z')",
    "INSERT INTO intake.read_stamp (taken_at, ticket_hash) VALUES (now(), repeat('3', 64))",
    "INSERT INTO devices.connector_client (client_id, metadata) VALUES ('c1', '{\"client_id\": \"c1\"}')",
    "INSERT INTO devices.connector_token (token_hash, kind, client_id, expires_at, body) VALUES (repeat('4', 64),"
    " 'access', 'c1', '2099-01-01', '{\"client_id\": \"c1\", \"expires_at\": 4070908800.0}')",
)
_TOKEN_HASHES = ("SELECT token_hash FROM devices.paired_device", "SELECT session_hash FROM devices.pc_sync_binding",
                 "SELECT token_sha256 FROM devices.reader_token", "SELECT ticket_hash FROM intake.read_stamp",
                 "SELECT token_hash FROM devices.connector_token")    # each hash the sentence speaks of


@posix
def test_the_report_names_the_files_that_hold_the_hashes_of_tokens(moved_pg, connection, tmp_path):
    pairing.make_cert("swhost", [], config.paths().etc)
    pairing.redeem_code(pairing.issue("phone").code)
    pairing.issue("tablet")                             # a code that still waits
    for statement in _TOKEN_ROWS:
        connection.execute(statement)
    out = tmp_path / "out"
    report = _export(connection, _empty_live(tmp_path), out)
    hashes = []
    for query in _TOKEN_HASHES:
        found = [value for value, in connection.execute(query)]
        assert found, query
        hashes += found
    held = {path.relative_to(out).as_posix() for path in out.rglob("*")
            if path.is_file() and path.relative_to(out).parts[0] not in ("native", "backup")
            and any(value.encode() in path.read_bytes() for value in hashes)}
    said = set(re.findall(r"\b(?:etc|state|web)/[\w/-]+(?:\.[a-z]+)?", rx.IN_NO_FILE))
    assert held == said
    assert rx.IN_NO_FILE in report["notes"]
    guide = (Path(__file__).resolve().parents[2] / "docs" / "enterprise.md").read_text(encoding="utf-8")
    assert all(f"`{name}`" in guide for name in said)
    codes = [value for value, in connection.execute("SELECT code_hmac FROM devices.pairing_invite")]
    assert codes and not any(value.encode() in path.read_bytes() for path in out.rglob("*") if path.is_file()
                             and path.relative_to(out).parts[0] != "backup" for value in codes)
