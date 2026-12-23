"""T09-1, server part: the one status of the database mode. Made-up folders and units; the database is a stand-in."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_console_core import app, helper  # noqa: F401 - the setup page's fixtures
from test_setup_page import client, env  # noqa: F401
from test_w01_t06_3 import Units, hub, posix_only  # noqa: F401 - hub is a fixture
from test_w01_t06_6 import _dump, database  # noqa: F401 - database is a fixture
from test_w01_t06_7 import sources  # noqa: F401 - sources is a fixture
from test_w01_t07_2 import _finish, _Row, activated  # noqa: F401 - activated is a fixture

from spoolwarden import datastore_mode as dm, datastore_status as ds, hostlayout, hub_view, pairing, readiness, status
from spoolwarden.api import middleware, router, routes_core
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise import rbac
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.enterprise.store import conversion_import, conversion_preflight, conversion_seals, conversion_validate
from spoolwarden.enterprise.store import conversion_recovery as recovery
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.web.intake.routes import IntakeRoutesMixin

ROOT = Path(__file__).resolve().parents[2]                                      # the repository
DOC = (ROOT / "docs" / "architecture" / "datastore-mode.md").read_text(encoding="utf-8")    # the format's contract
REASONS = {**dm.REASONS, **readiness.READY_REASONS}                             # every reason code there is
IDS = sorted({*REASONS, *(f"migration_interrupted.{way}" for way in dm.WAY_OUT_ACTIONS),
              "record.sealed_source", "record.stale_dataset"})                  # every action id there is


@pytest.fixture
def rec(tmp_path):
    """A record folder of this test's own; calling it writes the record for a mode."""
    own = pytest.MonkeyPatch()      # undone here, before the database harness looks at the record
    path = tmp_path / "authority" / dm.RECORD_NAME
    own.setattr(dm, "record_path", lambda: path)
    dm.forget_cache()
    dm.ensure_folder()

    def write(mode, generation=1, **fields):
        with dm.record_lock():
            dm.write_record(dm.Record(mode, generation=generation, **fields))

    yield write
    own.undo()
    dm.forget_cache()


# ---- reasons, actions, texts ----

@pytest.mark.parametrize("lang", ["en", "de", "ru"])
def test_every_reason_action_and_phase_has_a_text(lang):
    cat = json.loads((ROOT / "strings" / f"{lang}.json").read_text(encoding="utf-8"))
    keys = ([f"datastore_status_reason_{code}" for code in REASONS]
            + [f"datastore_status_action_{ident.replace('.', '_')}" for ident in IDS]
            + [f"datastore_status_phase_{phase}" for phase in ds.PHASES if phase] + ["datastore_status_unavailable"])
    assert [key for key in keys if not cat.get(key)] == []


def test_the_english_texts_are_the_code_s_own():
    cat = json.loads((ROOT / "strings" / "en.json").read_text(encoding="utf-8"))

    def text(key):
        return (cat[key].replace("{command}", cat["command_name"]).replace("{product}", cat["app_name"])
                .replace("{unit}", hostlayout.INVENTORY_UNIT))

    for code, sentence in REASONS.items():
        assert text(f"datastore_status_reason_{code}") == sentence
    for code, action in {**dm.ACTIONS, **readiness.READY_ACTIONS}.items():
        assert text(f"datastore_status_action_{code}") == action
    for way, action in dm.WAY_OUT_ACTIONS.items():
        assert text(f"datastore_status_action_migration_interrupted_{way}") == action
    for code in ("sealed_source", "stale_dataset"):
        assert text(f"datastore_status_action_record_{code}") == dm.RECORD_ACTIONS[code]


def test_the_contract_s_actions_are_the_code_s_own():
    """TF-16: one source for reason and action."""
    for code, action in {**dm.ACTIONS, **readiness.READY_ACTIONS}.items():
        if code in ("cutover_unreadable", "stale_dataset") and code in readiness.READY_REASONS:
            continue
        rows = re.findall(rf"(?m)^\| `{code}` \| [^|]+ \| ([^|]+?) \|$", DOC)
        assert rows and rows[0].startswith(action), code
    for field in ds._KEYS | set(ds.PHASES) - {""}:
        assert f"`{field}`" in DOC, field


# ---- every mode and every reason ----

@posix_only
@pytest.mark.parametrize("mode, fields, reason", [
    (dm.HOME, {}, ""), (dm.LEGACY_SPLIT, {}, ""), (dm.ENTERPRISE_PG, {"cutover_id": "a" * 32}, ""),
    (dm.MIGRATING, {"earlier_mode": dm.LEGACY_SPLIT}, "migrating"),
    (dm.RECOVERY_REQUIRED, {}, "recovery_required"),
    *[(dm.RECOVERY_REQUIRED, {"reason": code}, code) for code in dm.RECORD_REASONS if code],
])
def test_each_mode_of_the_record(rec, mode, fields, reason):
    rec(mode, 4, **fields)
    data = ds.view()
    assert (data["format"], data["available"], data["mode"], data["generation"], data["reason"]) == (
        1, True, mode, 4, reason)
    state = dm.read_mode()
    assert (data["message"], data["action"]) == (dm.REASONS.get(reason, ""), state.action)
    assert data["action_id"] in (("",) if not reason else IDS)
    assert (data["progress"], data["backup_age_s"], set(data["components"].values())) == ("none", None, {"unchecked"})


@posix_only
def test_a_missing_and_a_damaged_record(rec):
    assert ds.view()["action_id"] == "record_missing"
    dm.record_path().write_text("<half")
    dm.forget_cache()
    assert ds.view()["action_id"] == "record_unreadable"


@pytest.mark.parametrize("code", sorted(dm.REASONS))
def test_each_reason_of_the_mode(rec, monkeypatch, code):
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.RECOVERY_REQUIRED, code))
    data = ds.view()
    assert (data["reason"], data["message"], data["action"], data["action_id"]) == (
        code, dm.REASONS[code], dm.ACTIONS[code], code)


@pytest.mark.parametrize("way", sorted(dm.WAY_OUT_ACTIONS))
def test_the_advice_that_names_one_command_has_its_own_id(way):
    state = dm.ModeState(dm.RECOVERY_REQUIRED, "migration_interrupted", record_action=dm.WAY_OUT_ACTIONS[way])
    assert ds.action_id(state) == f"migration_interrupted.{way}"


@pytest.mark.parametrize("code, parts", [
    ("schema_mismatch", ("unchecked", "unchecked", "failed", "unchecked")),
    ("write_unavailable", ("unchecked", "unchecked", "ok", "unchecked")),
    ("privilege_missing", ("unchecked", "unchecked", "ok", "failed")),
    ("listener_pending", ("unchecked", "failed", "ok", "ok")),
    ("inventory_unavailable", ("failed", "ok", "ok", "ok")),
    ("database_unreachable", ("unchecked",) * 4),
    ("database_binding_mismatch", ("unchecked",) * 4),
    ("restore_pending", ("unchecked",) * 4),
])
def test_each_reason_of_the_readiness_check(rec, code, parts):
    rec(dm.ENTERPRISE_PG, cutover_id="a" * 32)
    data = ds.view(ready=lambda: {"ready": False, "reason": code})
    assert (data["reason"], data["message"], data["action"], data["action_id"]) == (
        code, readiness.READY_REASONS[code], readiness.READY_ACTIONS[code], code)
    assert data["components"] == dict(zip(ds.COMPONENTS, parts))
    assert f"not ready: {code}: " in "\n".join(ds.detail_lines(data))


def test_a_ready_hub_and_the_modes_that_are_not_asked(rec):
    rec(dm.ENTERPRISE_PG, cutover_id="a" * 32)
    assert set(ds.view(ready=lambda: {"ready": True})["components"].values()) == {"ok"}
    rec(dm.LEGACY_SPLIT, 2)
    data = ds.view(ready=lambda: pytest.fail("only ENTERPRISE_PG has parts to ask about"))
    assert set(data["components"].values()) == {"unchecked"}


def test_the_cli_reads_the_hub_s_answer(monkeypatch):
    from spoolwarden.apply import executor

    for said, answer in (("", {"ready": True}), ("u answered 503 schema_mismatch", {
            "ready": False, "reason": "schema_mismatch"}), ("u does not answer", None)):
        monkeypatch.setattr(executor, "https_local_refusal", lambda url, said=said: said)
        assert ds.ask_hub() == answer


# ---- the file ----

def _file(**changes) -> dict:
    data = {"format": 1, "run": "a" * 32, "phase": "import", "done": 1, "total": 3, "observed": "2026-12-23T10:00:00Z",
            "mode": dm.LEGACY_SPLIT, "generation": 1, "reason": "", "action": "", "backup_at": None,
            "components": dict.fromkeys(ds.COMPONENTS, "unchecked")}
    return {**data, **changes}


@posix_only
def test_a_checkpoint_is_for_all_to_read_and_keeps_what_the_next_does_not_give(rec):
    rec(dm.LEGACY_SPLIT)
    ds.publish("", backup_at=1000.5)
    assert ds.view()["progress"] == "none"
    ds.publish("import", run="a" * 32, done=1, total=3)
    ds.publish("import", run="a" * 32)
    assert stat.S_IMODE(ds.path().stat().st_mode) == 0o644 and ds.path().stat().st_size <= ds.MAX_BYTES
    assert [p.name for p in ds.path().parent.iterdir() if p.name.endswith(".tmp")] == []
    data = ds.view()
    assert (data["progress"], data["phase"], data["done"], data["total"]) == ("available", "import", 1, 3)
    assert data["backup_age_s"] > 1000
    assert ds.detail_lines(data)[0].startswith("conversion: import, 1 of 3, seen ")


@posix_only
@pytest.mark.parametrize("raw", [
    "{", "[]", json.dumps(_file(format=2)), json.dumps(_file(format=0)), json.dumps(_file(format=True)),
    json.dumps({**_file(), "path": "/etc"}), json.dumps({k: v for k, v in _file().items() if k != "done"}),
    json.dumps(_file(phase="almost")), json.dumps(_file(mode="OTHER")), json.dumps(_file(run="../x")),
    json.dumps(_file(done=-1)), json.dumps(_file(observed="now")), json.dumps(_file(components={})),
    json.dumps(_file(generation=2)), json.dumps(_file()) + " " * ds.MAX_BYTES,
])
def test_a_damaged_older_or_newer_file_is_unavailable(rec, raw):
    rec(dm.LEGACY_SPLIT)
    ds.path().write_text(json.dumps(_file()))
    assert ds.view()["progress"] == "available"
    ds.path().write_text(raw)
    data = ds.view()
    assert data["progress"] == "unavailable" and "phase" not in data and data["mode"] == dm.LEGACY_SPLIT
    assert ds.detail_lines(data) == ["conversion: status unavailable"]


@posix_only
def test_done_is_never_inferred(rec):
    """The mode says the Hub is on PostgreSQL; the file says only what the conversion wrote."""
    rec(dm.ENTERPRISE_PG, cutover_id="a" * 32)
    assert ds.view()["progress"] == "none"
    ds.publish("archive", run="a" * 32)
    assert ds.view()["phase"] == "archive"


@posix_only
def test_the_file_follows_a_later_record_and_goes_with_a_cleared_one(rec):
    rec(dm.LEGACY_SPLIT)
    ds.publish("freeze", run="a" * 32)
    rec(dm.MIGRATING, 2, earlier_mode=dm.LEGACY_SPLIT)
    data = ds.view()
    assert (data["progress"], data["mode"], data["phase"]) == ("available", dm.MIGRATING, "freeze")
    assert json.loads(ds.path().read_text())["reason"] == "migrating"
    rec(dm.ENTERPRISE_PG, 3, cutover_id="a" * 32)
    dm.clear_leftover()
    assert not ds.path().exists()


@posix_only
def test_a_checkpoint_that_cannot_be_written_stops_nothing(rec, monkeypatch, caplog):
    rec(dm.LEGACY_SPLIT)

    def full(*_a):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", full)
    ds.publish("freeze")
    assert "not published" in caplog.text and list(ds.path().parent.glob("*.tmp")) == []


# ---- the conversion publishes ----

@pytest.fixture
def seen(monkeypatch) -> list:
    """The file's content after each checkpoint."""
    out, real = [], ds.publish

    def publish(phase, **kwargs):
        real(phase, **kwargs)
        out.append(ds.load(kwargs.get("record"))[1])

    monkeypatch.setattr(ds, "publish", publish)
    return out


@pytest.fixture
def checked(monkeypatch):
    """A preflight that lets the conversion start, with a verified backup."""
    report = conversion_preflight.Report(backup_at=1000.0)
    monkeypatch.setattr(conversion_preflight, "check", lambda live: report)


def _start(hub, tmp_path, units, **more):
    return recovery.start(hub, accept=lambda report: True, work=tmp_path / "work", siem_targets=(), dump=_dump,
                          run=units.run, is_active=units.active, proc_root=tmp_path / "none", **more)


def _phases(seen) -> list[str]:
    out: list[str] = []
    for data in seen:
        if not out or out[-1] != data["phase"]:
            out.append(data["phase"])
    return out


def _killed(*_a, **_kw):
    raise RuntimeError("killed")


@posix_only
@pytest.mark.parametrize("stop", ["import", "check", "seal", "activate"])
def test_a_conversion_stopped_at_a_phase_then_resumed(hub, database, checked, tmp_path, monkeypatch, seen, stop):
    units = Units(hostlayout.HUB_UNIT)

    def activate(handover):
        handover.run.set_phase("activate")
        _killed()

    with monkeypatch.context() as patch:
        if stop == "import":
            patch.setattr(conversion_import, "import_frozen",
                          lambda owner, helper, run: (run.set_phase("import"), _killed()))
        elif stop == "check":
            patch.setattr(conversion_validate, "validate_frozen", _killed)
        elif stop == "seal":
            patch.setattr(conversion_seals, "seal", _killed)
        with pytest.raises(RuntimeError):
            _start(hub, tmp_path, units, activate=activate if stop == "activate" else None)
    data = ds.view()
    assert (data["progress"], data["phase"], data["mode"]) == ("available", stop, dm.MIGRATING)
    assert data["run"] == freezer.load_run().run_id and data["action_id"] == "migrating"
    seen.clear()
    recovery.resume(run=units.run, is_active=units.active, proc_root=tmp_path / "none")
    assert _phases(seen)[-2:] == ["check", "seal"] and ds.view()["phase"] == "seal"


@posix_only
def test_a_whole_start_names_every_step_and_the_backup(hub, database, checked, tmp_path, seen):
    _start(hub, tmp_path, Units(hostlayout.HUB_UNIT))
    assert _phases(seen) == ["", "freeze", "snapshot", "check", "seal"]
    assert {data["backup_at"] for data in seen} == {1000}


def test_the_preflight_hands_on_the_time_of_the_verified_backup(monkeypatch):
    facts = SimpleNamespace(listed=(), unfinished=(), backup=conversion_preflight.Backup(at=1000.0, database=False))
    for name in ("_record_refusals", "_inventory_refusals", "_database_refusals", "_data_refusals"):
        monkeypatch.setattr(conversion_preflight, name, lambda *a: ())
    assert conversion_preflight.evaluate(facts, now=0, schema=1, majors=()).backup_at == 1000.0


@posix_only
def test_a_freeze_that_fails_leaves_no_run_to_report(hub, database, tmp_path, seen):
    def dump(path, *, holder):
        assert ds.load()[1]["phase"] == "freeze"
        _killed()

    units = Units(hostlayout.HUB_UNIT)
    with pytest.raises(RuntimeError), freezer.conversion(hub, work=tmp_path / "work", siem_targets=(), dump=dump,
                                                         run=units.run, is_active=units.active,
                                                         proc_root=tmp_path / "none"):
        pass
    assert _phases(seen) == ["freeze", ""] and ds.view()["progress"] == "none"


@posix_only
def test_the_import_counts_the_domains_that_are_in(rec, monkeypatch, seen):
    rec(dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT)
    run = SimpleNamespace(run_id="a" * 32, cutover_id="b" * 32, earlier=dm.LEGACY_SPLIT, hashes_complete=True,
                          source=None, record=None, set_phase=lambda phase: None)
    monkeypatch.setattr(conversion_import, "current_run",
                        lambda connection: SimpleNamespace(run_id="a" * 32, domains={}))
    for name in ("_record_hashes", "set_phase", "_import_domain", "_advance"):
        monkeypatch.setattr(conversion_import, name, lambda *a: None)
    monkeypatch.setattr(conversion_import.core, "unchanged", lambda source: contextlib.nullcontext())
    monkeypatch.setattr(conversion_import, "_direct_tables", lambda adapters: ())
    conversion_import.import_frozen(None, None, run, adapters=("first", "second"))
    assert [(data["phase"], data["done"], data["total"]) for data in seen] == [
        ("import", 0, 2), ("import", 1, 2), ("import", 2, 2)]


@posix_only
def test_an_abandoned_conversion_says_so_and_a_refused_abandon_changes_nothing(hub, database, tmp_path, seen):
    units = Units(hostlayout.HUB_UNIT)
    with pytest.raises(RuntimeError), freezer.conversion(hub, work=tmp_path / "work", siem_targets=(), dump=_dump,
                                                         run=units.run, is_active=units.active,
                                                         proc_root=tmp_path / "none"):
        _killed()
    assert ds.view()["phase"] == "snapshot"
    database.answer = dm.DB_ROW
    with pytest.raises(freezer.FreezeRefused):
        recovery.abandon(run=units.run, is_active=units.active)
    assert ds.view()["phase"] == "snapshot"
    database.answer = dm.DB_NO_ROW
    seen.clear()
    recovery.abandon(run=units.run, is_active=units.active)
    assert _phases(seen) == ["abandoning", "abandoned"]
    data = ds.view()
    assert (data["phase"], data["mode"], data["progress"]) == ("abandoned", dm.LEGACY_SPLIT, "available")


@posix_only
def test_the_old_files_are_put_away_and_then_it_is_finished(hub, sources, activated, tmp_path):
    now = iter(range(0, 10_000, 100))
    with pytest.raises(freezer.FreezeRefused):
        _finish(hub, activated, tmp_path, failing=lambda: [_Row()], clock=lambda: next(now), sleep=lambda s: None)
    assert (ds.view()["phase"], ds.view()["mode"]) == ("archive", dm.ENTERPRISE_PG)
    _finish(hub, activated, tmp_path)
    assert ds.view()["phase"] == "finished"


# ---- who reads it ----

@posix_only
def test_show_and_status_read_it(rec, monkeypatch, capsys):
    rec(dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT)
    ds.publish("import", run="a" * 32, done=2, total=5, backup_at=0)
    assert cmd_datastore._handle_show(argparse.Namespace()) == 1
    out = capsys.readouterr().out
    assert "reason: migrating: " in out and "conversion: import, 2 of 5, seen " in out and "last backup: " in out
    row, = status.datastore_rows()
    assert "conversion: import, 2 of 5" in row.text
    ds.publish("finished", run="a" * 32)
    row, = status.datastore_rows()
    assert "conversion" not in row.text


@pytest.fixture
def api(rec, monkeypatch) -> TestClient:
    rec(dm.LEGACY_SPLIT)
    monkeypatch.setattr(pairing, "authorize", lambda token, client=None: ("phone", None) if token == "paired" else None)
    monkeypatch.setattr(hub_view, "last_backup", lambda: "1970-01-01T01:00:00+00:00")
    return TestClient(Starlette(routes=router.mount_routes(routes_core.ROUTES)))


PAIRED = {"Authorization": "Bearer paired"}     # a paired phone's header


@posix_only
def test_the_hub_s_route_answers_a_paired_device_only(api, rec):
    assert api.get("/api/datastore-status").status_code == 401
    reply = api.get("/api/datastore-status", headers=PAIRED)
    assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
    assert reply.json()["mode"] == dm.LEGACY_SPLIT and reply.json()["backup_age_s"] > 1000
    rec(dm.MIGRATING, 2, earlier_mode=dm.LEGACY_SPLIT)
    reply = api.get("/api/datastore-status", headers=PAIRED)     # the policy store refuses here: the mode, no more
    assert (reply.status_code, reply.json()) == (200, {"format": 1, "mode": dm.MIGRATING, "available": False})


@posix_only
def test_without_the_right_only_the_mode(api, rec, monkeypatch):
    short = {"format": 1, "mode": dm.LEGACY_SPLIT, "available": False}
    monkeypatch.setattr(middleware, "_device_caller",
                        lambda *a: ({"role": "test", "kind": "test"},
                                    SimpleNamespace(restrictions=("must_change_password",))))
    monkeypatch.setattr(rbac, "is_admin_role", lambda role: False)
    monkeypatch.setattr(middleware, "_rbac_denied", lambda *a: None)
    monkeypatch.setattr(middleware, "_legacy_device_tokens_disabled", lambda *a: False)
    assert api.get("/api/datastore-status", headers=PAIRED).json() == short

    def offline(*_a):
        raise StoreUnavailable("offline")

    rec(dm.MIGRATING, 2, earlier_mode=dm.LEGACY_SPLIT)
    monkeypatch.setattr(middleware, "_device_caller", offline)
    reply = api.get("/api/datastore-status", headers=PAIRED)
    assert (reply.status_code, reply.json()) == (200, {**short, "mode": dm.MIGRATING})


def test_the_rights_are_those_of_the_checks():
    for path in ("/api/datastore-status", "/intake/api/datastore-status", "/setup/api/datastore-status"):
        assert rbac.route_permission("GET", path) == rbac.route_permission("GET", "/api/health")
    route = ("GET", "/api/datastore-status")
    assert route in middleware.WEB_ROUTES and route in middleware.VIEWER_ROUTES


def test_the_web_app_s_twin_asks_the_hub():
    async def hub_get(path):
        return path

    twin = IntakeRoutesMixin.datastore_status_twin
    assert asyncio.run(twin(SimpleNamespace(_hub_get=hub_get), None)) == "/api/datastore-status"
    source = (ROOT / "server" / "spoolwarden" / "web" / "intake" / "routes.py").read_text(encoding="utf-8")
    assert '("/intake/api/datastore-status", self.datastore_status_twin, ["GET"])' in source


@posix_only
def test_the_setup_console_s_route(app, rec, monkeypatch):
    from spoolwarden.setup_page.app import SetupPage

    rec(dm.LEGACY_SPLIT)
    monkeypatch.setattr(ds, "ask_hub", lambda: None)
    c = client(app)
    reply = c.get("/setup/api/datastore-status")
    assert reply.status_code == 200 and reply.json()["available"] is True
    authorize = SetupPage._authorize_request
    principal = SimpleNamespace(restrictions=("must_change_password",))

    async def restricted(self, request, **kwargs):
        result = await authorize(self, request, **kwargs)
        request.state.enterprise_on = True
        request.state.enterprise_user = {"role": "operator"}
        request.state.principal = principal
        return result

    monkeypatch.setattr(SetupPage, "_authorize_request", restricted)
    assert c.get("/setup/api/datastore-status").json() == {"format": 1, "mode": dm.LEGACY_SPLIT, "available": False}
