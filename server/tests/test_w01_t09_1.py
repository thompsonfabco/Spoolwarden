"""T09-1, server part: the one status of the database mode. Made-up folders and units; the database is a stand-in."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.testclient import TestClient
from test_console_core import app, helper  # noqa: F401 - the setup page's fixtures
from test_datastore_ready import bound_database  # noqa: F401 - a real database of its own
from test_setup_page import client, env  # noqa: F401
from test_w01_t06_3 import Units, hub, posix_only  # noqa: F401 - hub is a fixture
from test_w01_t06_6 import _dump, database  # noqa: F401 - database is a fixture
from test_w01_t06_7 import sources  # noqa: F401 - sources is a fixture
from test_w01_t07_2 import _finish, _Row, activated  # noqa: F401 - activated is a fixture

from spoolwarden import config, datastore_mode as dm, datastore_status as ds, hostlayout, hub_view, pairing, readiness, status
from spoolwarden.api import middleware, router, routes_core
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise import rbac
from spoolwarden.enterprise.store import activation_archive
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.enterprise.store import conversion_import, conversion_preflight, conversion_seals, conversion_validate
from spoolwarden.enterprise.store import conversion_recovery as recovery
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.web.intake.routes import IntakeRoutesMixin
from spoolwarden.web.slots import SlotError

ROOT = Path(__file__).resolve().parents[2]                                      # the repository
DOC = (ROOT / "docs" / "architecture" / "datastore-mode.md").read_text(encoding="utf-8")    # the format's contract
REAL_VALIDATE = conversion_validate.validate_frozen      # taken before the database fixture replaces it
REASONS = {**dm.REASONS, **readiness.READY_REASONS, **ds.REASONS}               # every reason code there is
IDS = sorted({*REASONS, *ds.ACTIONS, *(f"migration_interrupted.{way}" for way in dm.WAY_OUT_ACTIONS),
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
        return (cat[key].replace("{command}", cat["command_name"])
                .replace("{unit}", hostlayout.INVENTORY_UNIT))     # sent as the answer's `unit`

    for code, sentence in REASONS.items():
        assert text(f"datastore_status_reason_{code}") == sentence
    for code, action in {**dm.ACTIONS, **readiness.READY_ACTIONS, **ds.ACTIONS}.items():
        assert text(f"datastore_status_action_{code.replace('.', '_')}") == action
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
    for code, action in ds.ACTIONS.items():
        assert f"| `{code}` | {ds.REASONS[code.split('.')[0]]} | {action} |" in DOC, code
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
    unit = hostlayout.INVENTORY_UNIT if code == "inventory_unavailable" else None      # fills `{unit}`
    assert data.get("unit") == unit == ds.withheld(lambda: {"ready": False, "reason": code}).get("unit")
    assert f"not ready: {code}: " in "\n".join(ds.detail_lines(data))


def test_a_ready_hub_and_the_modes_that_are_not_asked(rec, monkeypatch):
    rec(dm.ENTERPRISE_PG, cutover_id="a" * 32)
    monkeypatch.setattr(config, "load_files_raw", lambda: {"inventory_backend": "native"})
    assert set(ds.view(ready=lambda: {"ready": True})["components"].values()) == {"ok"}
    rec(dm.LEGACY_SPLIT, 2)
    data = ds.view(ready=lambda: pytest.fail("only ENTERPRISE_PG has parts to ask about"))
    assert set(data["components"].values()) == {"unchecked"}


def test_the_cli_reads_the_hub_s_answer(monkeypatch):
    from spoolwarden.apply import executor

    for said, answer in (("", {"ready": True}), ("u answered 503 schema_mismatch", {
            "ready": False, "reason": "schema_mismatch"}), ("u does not answer", None)):
        monkeypatch.setattr(executor, "https_local_refusal", lambda url, said=said, **kw: said)
        assert ds.ask_hub() == answer


# ---- the file ----

def _file(**changes) -> dict:
    data = {"format": 1, "run": "a" * 32, "phase": "import", "done": 1, "total": 3, "observed": "2026-12-23T10:00:00Z",
            "mode": dm.LEGACY_SPLIT, "generation": 1, "cutover": "", "reason": "", "action": "", "backup_at": None,
            "components": dict.fromkeys(ds.COMPONENTS, "unchecked")}
    return {**data, **changes}


@posix_only
def test_a_checkpoint_is_for_all_to_read_and_keeps_what_the_next_does_not_give(rec):
    rec(dm.LEGACY_SPLIT)
    ds.publish("", backup_at=1000.5)
    assert ds.view()["progress"] == "none"
    with ds.running():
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
    json.dumps(_file(done=4)), json.dumps(_file(cutover="b" * 16)), json.dumps(_file(cutover="X")),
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
    assert data["run"] == freezer.load_run().run_id and data["action_id"] == "conversion_stopped"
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
        assert ds.load()[1]["phase"] == "snapshot"     # the copying, not the stopping of writes
        _killed()

    units = Units(hostlayout.HUB_UNIT)
    with pytest.raises(RuntimeError), freezer.conversion(hub, work=tmp_path / "work", siem_targets=(), dump=dump,
                                                         run=units.run, is_active=units.active,
                                                         proc_root=tmp_path / "none"):
        pass
    assert _phases(seen) == ["freeze", "snapshot", ""] and ds.view()["progress"] == "none"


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
    row, = status.datastore_rows()
    assert "conversion" not in row.text and row.state == status.OK     # an abandoned run has no news to keep showing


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
    with ds.running():
        ds.publish("import", run="a" * 32, done=2, total=5, backup_at=0)
        assert cmd_datastore._handle_show(argparse.Namespace()) == 1
        out = capsys.readouterr().out
        assert "reason: migrating: " in out and "conversion: import, 2 of 5, seen " in out and "last backup: " in out
        row, = status.datastore_rows()
    assert "conversion: import, 2 of 5" in row.text and "stopped" not in row.text
    dead, = status.datastore_rows()
    assert ds.REASONS[ds.STOPPED] in dead.text and dead.fix == ds.ACTIONS[ds.STOPPED] and dead.state == status.FAIL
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
PUBLIC = {"format", "available", "mode", "reason", "action", "action_id"}      # exactly what anyone may be told


def _public(mode, reason=""):
    return {"format": 1, "available": False, "mode": mode, "reason": reason, "action": dm.ACTIONS.get(reason, ""),
            "action_id": reason}


@posix_only
def test_the_hub_s_route_answers_a_paired_device_only(api, rec):
    assert api.get("/api/datastore-status").status_code == 401
    reply = api.get("/api/datastore-status", headers=PAIRED)
    assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
    assert reply.json()["mode"] == dm.LEGACY_SPLIT and reply.json()["backup_age_s"] > 1000
    rec(dm.MIGRATING, 2, earlier_mode=dm.LEGACY_SPLIT)
    reply = api.get("/api/datastore-status", headers=PAIRED)     # no sign-in here: what /api/ready tells anyone
    assert (reply.status_code, reply.json()) == (200, _public(dm.MIGRATING, "migrating"))


@posix_only
def test_without_the_right_only_the_mode(api, rec, monkeypatch):
    short = _public(dm.LEGACY_SPLIT)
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
    assert (reply.status_code, reply.json()) == (200, _public(dm.MIGRATING, "migrating"))


def test_the_rights_are_those_of_the_checks():
    for path in ("/api/datastore-status", "/intake/api/datastore-status", "/setup/api/datastore-status"):
        assert rbac.route_permission("GET", path) == rbac.route_permission("GET", "/api/health")
    route = ("GET", "/api/datastore-status")
    assert route in middleware.WEB_ROUTES and route in middleware.VIEWER_ROUTES


class _Twin:
    """The web unit's route with a Hub of the test's own."""

    datastore_status_twin = IntakeRoutesMixin.datastore_status_twin      # the route under test
    _kit_refusal = staticmethod(IntakeRoutesMixin._kit_refusal)          # the web unit's own refusal of a Hub error

    def __init__(self, said, home=True):
        self.said, self.home, self.signed_in, self.asked = said, home, 0, []
        self.kit = SimpleNamespace(get=self.get)

    def get(self, path, *, timeout):
        self.asked.append((path, timeout))
        if isinstance(self.said, Exception):
            raise self.said
        return self.said

    def _lan(self, request):
        return self.home

    def api(self, fn):
        async def route(request):
            self.signed_in += 1
            return JSONResponse(await fn(request))
        return route

    def ask(self):
        reply = asyncio.run(self.datastore_status_twin(None))
        return reply.status_code, json.loads(reply.body)


def test_the_web_app_s_twin(rec):
    rec(dm.LEGACY_SPLIT)
    full = {"format": 1, "available": True, "mode": dm.LEGACY_SPLIT}
    twin = _Twin(full)
    assert twin.ask() == (200, full) and twin.signed_in == 1        # the rights of this page's user decide
    assert twin.asked == [("/api/datastore-status", ds.ASK_SECONDS)]
    twin = _Twin(_public(dm.LEGACY_SPLIT))
    assert twin.ask() == (200, _public(dm.LEGACY_SPLIT)) and twin.signed_in == 0     # no sign-in is asked for it
    twin = _Twin(SlotError("away", code="unreachable"))
    assert twin.ask() == (200, {**_public(dm.LEGACY_SPLIT), "reason": ds.UNANSWERED,
                                "action": ds.ACTIONS[ds.UNANSWERED], "action_id": ds.UNANSWERED})
    assert _Twin(SlotError("unpaired", code="unpaired", http=401)).ask()[0] == 502
    assert _Twin(full, home=False).ask()[0] == 403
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
    assert c.get("/setup/api/datastore-status").json() == _public(dm.LEGACY_SPLIT)


# ---- the second review: the check of the import, what is kept, what is stale ----

@posix_only
@pytest.mark.parametrize("finding", [False, True])
def test_the_real_check_of_the_import_keeps_the_status_readable(hub, database, checked, tmp_path, monkeypatch, caplog,
                                                                finding):
    during = []

    def validate(*_a, **_kw):
        during.append(ds.view())
        found = [conversion_validate.Finding("collision", "t", "k", "s")] if finding else []
        return conversion_validate.Report(1, found, [])

    monkeypatch.setattr(conversion_validate, "validate_frozen", REAL_VALIDATE)
    monkeypatch.setattr(conversion_validate, "validate", validate)
    monkeypatch.setattr(conversion_validate, "describe", lambda report: "report")
    units = Units(hostlayout.HUB_UNIT)
    with (pytest.raises(freezer.FreezeRefused) if finding else contextlib.nullcontext()):
        _start(hub, tmp_path, units)
    assert (during[0]["progress"], during[0]["phase"], during[0]["reason"]) == ("available", "check", "migrating")
    data = ds.view()
    assert (data["progress"], data["phase"]) == ("available", "check" if finding else "seal")
    assert data["reason"] == ds.STOPPED and data["backup_age_s"] is not None
    assert "not published" not in caplog.text       # every name the conversion uses is one a reader takes


@posix_only
def test_what_no_reader_would_take_is_not_written(rec, caplog):
    rec(dm.LEGACY_SPLIT)
    ds.publish("", backup_at=1000)
    before = ds.path().read_bytes()
    ds.publish("validate", run="a" * 32)
    ds.publish("import", run="a" * 32, done=4, total=3)
    assert ds.path().read_bytes() == before and ds.view()["backup_age_s"] > 1000 and "not published" in caplog.text


@posix_only
def test_an_older_file_or_another_installation_s_is_not_taken_over(rec):
    rec(dm.LEGACY_SPLIT)
    for stale in (_file(generation=3), _file(generation=0), _file(generation=1, cutover="c" * 16)):
        ds.path().write_text(json.dumps(stale))
        rec(dm.MIGRATING, 2, earlier_mode=dm.LEGACY_SPLIT)
        assert ds.view()["progress"] == "unavailable", stale
        rec(dm.LEGACY_SPLIT, 1)
    rec(dm.ENTERPRISE_PG, 4, cutover_id="a" * 32)
    ds.path().write_text(json.dumps(_file(phase="finished", generation=4, mode=dm.ENTERPRISE_PG, cutover="c" * 16)))
    assert ds.view()["progress"] == "unavailable"        # the same number, another cutover
    ds.path().write_text(json.dumps(_file(phase="import", generation=4)))
    assert ds.view()["progress"] == "unavailable"        # the same number, from before there was a cutover


@posix_only
def test_a_second_migrate_that_is_refused_writes_nothing(hub, database, checked, tmp_path, monkeypatch):
    monkeypatch.setattr(conversion_seals, "seal", _killed)
    units = Units(hostlayout.HUB_UNIT)
    with pytest.raises(RuntimeError):
        _start(hub, tmp_path, units)
    before = ds.path().read_bytes()
    with pytest.raises(freezer.FreezeRefused):
        _start(hub, tmp_path, units)
    assert ds.path().read_bytes() == before


@posix_only
def test_a_reader_tries_a_second_time(rec, monkeypatch):
    rec(dm.LEGACY_SPLIT)
    ds.publish("freeze")
    real, said = ds._load, []
    monkeypatch.setattr(ds, "_load", lambda record: said.append(1) or (("unavailable", None) if len(said) == 1
                                                                     else real(record)))
    assert ds.load()[0] == "ok" and len(said) == 2


@posix_only
def test_the_checkpoint_has_an_age_and_it_is_never_below_nought(rec):
    rec(dm.LEGACY_SPLIT)
    for observed, low in (("2099-01-01T00:00:00Z", True), ("2000-01-01T00:00:00Z", False)):
        ds.path().write_text(json.dumps(_file(observed=observed)))
        age = ds.view()["observed_age_s"]
        assert age == 0 if low else age > 10 ** 8


def test_an_external_inventory_is_not_called_ok(rec, monkeypatch):
    rec(dm.ENTERPRISE_PG, cutover_id="a" * 32)
    monkeypatch.setattr(config, "load_files_raw", lambda: {"inventory_backend": "external"})
    parts = ds.view(ready=lambda: {"ready": True})["components"]
    assert parts == {"inventory": "unchecked", "listener": "ok", "schema": "ok", "privileges": "ok"}


def test_an_unready_hub_is_not_asked_for_its_last_backup(rec):
    rec(dm.ENTERPRISE_PG, cutover_id="a" * 32)
    ds.view(ready=lambda: {"ready": False, "reason": "database_unreachable"},
            last_backup=lambda: pytest.fail("a database that does not answer is asked again"))


@pytest.mark.parametrize("said, reason", [
    ("u answered 503 stale_dataset", "stale_dataset"), ("u answered 503 cutover_unreadable", "cutover_unreadable"),
    ("u does not answer (URLError)", ds.UNANSWERED), ("u answered 500", ds.UNANSWERED),
])
def test_no_answer_is_never_shown_as_healthy(rec, monkeypatch, capsys, said, reason):
    from spoolwarden.apply import executor

    rec(dm.ENTERPRISE_PG, cutover_id="a" * 32)
    monkeypatch.setattr(executor, "https_local_refusal", lambda url, **kw: said)
    data = ds.view(ready=ds.ask_hub)
    assert (data["reason"], data["action_id"]) == (reason, reason) and data["message"] and data["action"]
    assert cmd_datastore._handle_show(argparse.Namespace()) == 1
    assert f"not ready: {reason}: " in capsys.readouterr().out
    assert set(ds.withheld(ds.ask_hub)) == PUBLIC and ds.withheld(ds.ask_hub)["reason"] == reason


# ---- a run that ended without finishing or abandoning ----

def _kill_at(point, work) -> bool:
    """Run `work` in a child that dies, as on a power cut, at this point: point 2n before the n-th write of the status,
    2n+1 after it. True when it died there."""
    pid = os.fork()
    if pid == 0:
        count = [0]

        def dying(real):
            def call(*a, **kw):
                if count[0] == point:
                    os._exit(7)
                real(*a, **kw)
                if count[0] + 1 == point:
                    os._exit(7)
                count[0] += 2
            return call

        ds.publish, ds.follow = dying(ds.publish), dying(ds.follow)    # the child's own copy
        try:
            work()
        finally:
            os._exit(0)
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    dm.forget_cache()
    return code == 7


def _assert_true_or_names_the_word(where):
    data, state = ds.view(), dm.read_mode()
    unfinished = freezer.run_file().exists()
    if state.mode == dm.RECOVERY_REQUIRED:
        assert data["action_id"].startswith("migration_interrupted"), (where, data)
    elif unfinished:
        words = {dm.LEGACY_SPLIT: "conversion_stopped.abandon", dm.ENTERPRISE_PG: "conversion_stopped.resume"}
        assert data["reason"] == ds.STOPPED, (where, data)
        assert data["action_id"] in (words.get(state.mode, "conversion_stopped"), "conversion_stopped.abandon"), (
            where, data)
    else:       # no run is left: nothing may still be shown as going on
        assert data["reason"] in ("", ds.STOPPED), (where, data)
        if data.get("phase") not in (None, "finished", "abandoned"):
            assert data["reason"] == ds.STOPPED, (where, data)


@posix_only
def test_every_stop_of_a_conversion_is_true_or_names_the_word(hub, database, checked, tmp_path, monkeypatch):
    units = Units(hostlayout.HUB_UNIT)
    first = dm.record_path().read_bytes()
    point = 0
    while True:
        died = _kill_at(point, lambda: _start(hub, tmp_path, units))
        _assert_true_or_names_the_word(f"at once, point {point}")
        if dm.read_mode().mode == dm.MIGRATING:        # the boot check's own case; a file mode it only confirms
            assert dm.check_start(probe=database.probe)[0] == 0
        dm.forget_cache()
        _assert_true_or_names_the_word(f"after the boot check, point {point}")
        if freezer.run_file().exists():
            if dm.read_mode().mode != dm.RECOVERY_REQUIRED:
                recovery.abandon(run=units.run, is_active=units.active)     # the word it named
                data = ds.view()
                assert (data["reason"], data.get("phase")) == ("", "abandoned"), (point, data)
        if not died:
            break
        freezer.run_file().unlink(missing_ok=True)
        dm.record_path().write_bytes(first)         # the next point starts from the same installation
        dm.record_path().with_name(ds.FILE_NAME).unlink(missing_ok=True)
        dm.forget_cache()
        point += 1
    assert point > 10


@posix_only
def test_every_stop_of_an_abandon_is_true_or_names_the_word(hub, database, checked, tmp_path, monkeypatch):
    units = Units(hostlayout.HUB_UNIT)
    with monkeypatch.context() as patch:
        patch.setattr(conversion_seals, "seal", _killed)
        with pytest.raises(RuntimeError):
            _start(hub, tmp_path, units)
    kept = {p: p.read_bytes() for p in dm.record_path().parent.iterdir() if p.is_file()}
    snapshot = tmp_path / "kept-work"
    shutil.copytree(tmp_path / "work", snapshot)
    point = 0
    while True:
        died = _kill_at(point, lambda: recovery.abandon(run=units.run, is_active=units.active))
        _assert_true_or_names_the_word(f"abandon, point {point}")
        if not freezer.run_file().exists():     # the end is written before the run file goes
            assert ds.view()["phase"] == "abandoned", (point, ds.view())
        if freezer.run_file().exists():
            recovery.abandon(run=units.run, is_active=units.active)
        data = ds.view()
        if data["reason"] == ds.STOPPED:        # the run file is gone: the word answers "none" and writes the end
            with pytest.raises(freezer.FreezeRefused):
                recovery.abandon(run=units.run, is_active=units.active)
        assert (ds.view()["reason"], ds.view().get("phase")) == ("", "abandoned"), (point, ds.view())
        if not died:
            break
        for path, raw in kept.items():
            path.write_bytes(raw)
        shutil.copytree(snapshot, tmp_path / "work", dirs_exist_ok=True)
        dm.forget_cache()
        point += 1
    assert point > 3


@posix_only
def test_an_end_that_could_not_be_written_is_written_by_the_next_answer(hub, sources, activated, tmp_path,
                                                                        monkeypatch):
    real = ds.publish

    def full(phase, **kwargs):
        if phase != "finished":
            real(phase, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ds, "publish", full)
        _finish(hub, activated, tmp_path)
    data = ds.view()
    assert (data["phase"], data["action_id"]) == ("archive", "conversion_stopped.resume")
    assert "complete" in _finish(hub, activated, tmp_path)[0]
    assert (ds.view()["phase"], ds.view()["reason"]) == ("finished", "")


@posix_only
def test_an_abandon_whose_end_could_not_be_written_is_settled_by_the_next(hub, database, checked, tmp_path,
                                                                          monkeypatch):
    units = Units(hostlayout.HUB_UNIT)
    with monkeypatch.context() as patch:
        patch.setattr(conversion_seals, "seal", _killed)
        with pytest.raises(RuntimeError):
            _start(hub, tmp_path, units)
    real = ds.publish

    def full(phase, **kwargs):
        if phase != "abandoned":
            real(phase, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ds, "publish", full)
        recovery.abandon(run=units.run, is_active=units.active)
    assert (ds.view()["phase"], ds.view()["action_id"]) == ("abandoning", "conversion_stopped.abandon")
    with pytest.raises(freezer.FreezeRefused):
        recovery.abandon(run=units.run, is_active=units.active)
    assert (ds.view()["phase"], ds.view()["reason"]) == ("abandoned", "")


@posix_only
def test_a_stopped_activated_run_wants_resume_and_a_running_one_is_left_alone(hub, sources, activated, tmp_path):
    assert ds.view()["action_id"] == "conversion_stopped.resume"
    assert ds.view(ready=lambda: None)["action_id"] == "conversion_stopped.resume"      # its units are stopped
    seen_while_running = []
    _finish(hub, activated, tmp_path, failing=lambda: seen_while_running.append(ds.view()["reason"]) or [])
    assert seen_while_running == [""] and ds.view()["phase"] == "finished"


# ---- the sign-in that cannot be read ----

@posix_only
def test_no_worker_queues_for_a_sign_in_that_fails(rec, monkeypatch):
    rec(dm.LEGACY_SPLIT)
    lock = threading.Lock()

    def slow(token, client=None):
        with lock:          # as the pairing lock: one after another
            time.sleep(1.5)
        raise StoreUnavailable("away")

    monkeypatch.setattr(pairing, "authorize", slow)
    with TestClient(Starlette(routes=router.mount_routes(routes_core.ROUTES))) as c, ThreadPoolExecutor(8) as pool:
        def ask(_n):
            start = time.monotonic()
            reply = c.get("/api/datastore-status", headers=PAIRED)
            return reply.status_code, reply.json(), time.monotonic() - start

        answers = list(pool.map(ask, range(8)))
    assert {code for code, _b, _t in answers} == {200} and all(set(b) == PUBLIC for _c, b, _t in answers)
    assert max(took for _c, _b, took in answers) < 3.0


@contextlib.contextmanager
def _away(how, cluster, name):
    """Take the database away: stopped, frozen (the port accepts, nothing answers) or refusing the Hub's login."""
    if how == "stopped":
        cluster.stop(mode="fast")
        try:
            yield
        finally:
            cluster.start()
    elif how == "refusing":
        with psycopg.connect(cluster.conninfo("postgres"), autocommit=True) as admin:
            admin.execute(f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS false')
            admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s", (name,))
        try:
            yield
        finally:
            with psycopg.connect(cluster.conninfo("postgres"), autocommit=True) as admin:
                admin.execute(f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS true')
    else:
        with psycopg.connect(cluster.conninfo("postgres"), autocommit=True) as admin:
            data = Path(admin.execute("SHOW data_directory").fetchone()[0])
        master = int((data / "postmaster.pid").read_text().split()[0])
        stopped = [master]
        os.kill(master, signal.SIGSTOP)
        for entry in Path("/proc").glob("[0-9]*/stat"):
            with contextlib.suppress(OSError, ValueError):
                if int(entry.read_text().rsplit(")", 1)[1].split()[1]) == master:
                    os.kill(int(entry.parent.name), signal.SIGSTOP)
                    stopped.append(int(entry.parent.name))
        try:
            yield
        finally:
            for pid in reversed(stopped):
                os.kill(pid, signal.SIGCONT)


@pytest.fixture
def three(bound_database, app, monkeypatch):  # noqa: F811
    """The phone's, the web app's and the setup console's status over one real database with real pairing."""
    from spoolwarden import api as hub_api

    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", os.urandom(32).hex())
    pairing.make_cert("localhost", [], config.paths().etc)
    monkeypatch.setattr(readiness, "_probe_inventory", lambda: None)     # no inventory service runs here
    c = TestClient(hub_api.create_app(sm=object()), raise_server_exceptions=False)
    phone = pairing.redeem_code(pairing.issue("phone").code)
    web = pairing.redeem_code(pairing.issue("web (MCP)", role=pairing.WEB_ROLE).code)

    def hub(token):
        return c.get("/api/datastore-status", headers={"Authorization": f"Bearer {token}"} if token else {})

    def get(path, *, timeout):
        start = time.monotonic()
        reply = hub(web)
        assert time.monotonic() - start < timeout
        return reply.json()

    twin = _Twin(None)
    twin.kit = SimpleNamespace(get=get)
    monkeypatch.setattr(ds, "ask_hub", lambda: {k: v for k, v in readiness.probe().items() if k != "mode"})
    console = client(app)

    def setup():
        reply = console.get("/setup/api/datastore-status")
        return reply.status_code, reply.json()

    routes = {"hub": lambda: (lambda r: (r.status_code, r.json()))(hub(phone)), "web": twin.ask, "setup": setup}
    with c, console:        # one event loop for all of a server's requests, as in the Hub and the console
        yield SimpleNamespace(hub=hub, phone=phone, routes=routes, name=bound_database.database_name)


@posix_only
@pytest.mark.datastore_record      # it has a record of its own
@pytest.mark.parametrize("how", ["healthy", "stopped", "frozen", "refusing"])
def test_the_three_routes_with_a_real_database_and_pairing(three, pg_cluster, how):
    assert three.hub(three.phone).json()["available"] is True
    with contextlib.nullcontext() if how == "healthy" else _away(how, pg_cluster, three.name):
        for name, ask in three.routes.items():
            readiness._cache = None
            start = time.monotonic()
            code, body = ask()
            took = time.monotonic() - start
            assert code == 200 and took < (6.0 if how == "healthy" or name == "hub" else 3.0), (name, code, took, body)
            if how == "healthy":     # the console has no sign-in here, so it gets the public answer
                assert body["available"] is (name != "setup") and body["reason"] == "", (name, body)
            else:
                assert set(body) == PUBLIC and body["reason"] and body["action"], (name, body)
                assert body["reason"] == readiness.probe()["reason"], (name, body)
        readiness._cache = None
        start = time.monotonic()
        assert three.hub(None).status_code == 401 and time.monotonic() - start < 3.0
    if how == "healthy":
        with ThreadPoolExecutor(60) as pool:
            replies = list(pool.map(lambda _n: three.hub(three.phone), range(60)))
        assert [r.json()["available"] for r in replies] == [True] * 60


@posix_only
@pytest.mark.datastore_record
@pytest.mark.parametrize("name", ["hub", "web", "setup"])
def test_a_database_that_goes_silent_under_a_kept_readiness_answer(three, pg_cluster, monkeypatch, name):
    """Readiness still says ready for a moment: the sign-in lookup has the readiness check's limit of its own."""
    ask = three.routes[name]
    assert ask()[0] == 200
    readiness._cache = None
    assert readiness.probe()["ready"] is True
    kept = readiness._cache
    monkeypatch.setattr(readiness, "_cache", (kept[0], time.monotonic() + 600, kept[2]))    # still kept
    with _away("frozen", pg_cluster, three.name):
        for _again in range(2):          # the second one meets the lookup that is still waiting
            start = time.monotonic()
            code, body = ask()
            took = time.monotonic() - start
            print(f"kept answer, frozen: {name} {took:.2f} s {body.get('reason')}")
            assert code == 200 and took < 3.0, (name, code, took, body)
            assert set(body) == PUBLIC and body["reason"] == "database_unreachable", (name, body)
    readiness._cache = None
    until = time.monotonic() + 15
    while ask()[1].get("reason") and time.monotonic() < until:     # the waiting lookup ends by itself
        time.sleep(0.2)
    assert ask()[1]["reason"] == ""


@posix_only
@pytest.mark.parametrize("slow", ["lookup", "answer"])
def test_phones_at_once_on_a_healthy_hub_all_get_the_status(rec, monkeypatch, slow):
    """One lookup at a time, but only the lookup: what follows it does not hold the others up."""
    rec(dm.LEGACY_SPLIT)
    lock = threading.Lock()

    def authorize(token, client=None):
        with lock:
            time.sleep(0.05 if slow == "lookup" else 0)     # 60 of them take longer than one waits for a stuck one
        return ("phone", None)

    def last_backup():
        time.sleep(0.2 if slow == "answer" else 0)

    monkeypatch.setattr(pairing, "authorize", authorize)
    monkeypatch.setattr(hub_view, "last_backup", last_backup)
    with TestClient(Starlette(routes=router.mount_routes(routes_core.ROUTES))) as c, ThreadPoolExecutor(60) as pool:
        replies = list(pool.map(lambda _n: c.get("/api/datastore-status", headers=PAIRED), range(60)))
    assert [r.json()["available"] for r in replies] == [True] * 60


@posix_only
def test_no_worker_waits_its_turn_without_a_limit_on_a_slow_database(rec, monkeypatch):
    rec(dm.LEGACY_SPLIT)
    lock = threading.Lock()

    def authorize(token, client=None):
        with lock:
            time.sleep(1.5)
        return ("phone", None)

    monkeypatch.setattr(pairing, "authorize", authorize)
    monkeypatch.setattr(hub_view, "last_backup", lambda: None)
    with TestClient(Starlette(routes=router.mount_routes(routes_core.ROUTES))) as c, ThreadPoolExecutor(8) as pool:
        def ask(_n):
            start = time.monotonic()
            reply = c.get("/api/datastore-status", headers=PAIRED)
            return reply.status_code, time.monotonic() - start

        answers = list(pool.map(ask, range(8)))
    assert {code for code, _t in answers} == {200} and max(took for _c, took in answers) < 4.5


@posix_only
def test_a_fresh_activation_s_run_is_not_called_stopped_while_its_apply_goes_on(rec, tmp_path):
    from spoolwarden.apply import executor

    rec(dm.ENTERPRISE_PG, cutover_id="a" * 32)
    dm.record_path().with_name(ds._RUN_FILE).write_text("<migration-run/>")     # left to Phase 2 to end
    ex = SimpleNamespace(root=Path("/"))
    with executor._activating(ex, [executor.Action("datastore_activate_fresh")], lock=object()):
        assert ds.view()["reason"] == ""
    assert ds.view()["action_id"] == "conversion_stopped.resume"


# ---- an abandon never ends a run that is finished elsewhere; one command at a time ----

@posix_only
def test_an_abandon_that_finds_no_run_file_does_not_write_finished(hub, sources, activated, tmp_path):
    now = iter(range(0, 10_000, 100))
    with pytest.raises(freezer.FreezeRefused):
        _finish(hub, activated, tmp_path, failing=lambda: [_Row()], clock=lambda: next(now), sleep=lambda s: None)
    freezer.run_file().unlink()         # lost; the archive's journal still says what is left
    with pytest.raises(freezer.FreezeRefused, match="no conversion is unfinished"):
        recovery.abandon(hub)
    assert (ds.view()["phase"], ds.view()["action_id"]) == ("archive", "conversion_stopped.resume")


@contextlib.contextmanager
def _another_command(seconds: float | None = None):
    """The run lock as another process holds it, for `seconds` or until the block ends."""
    import fcntl

    fd = os.open(ds.path().parent, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    timer = threading.Timer(seconds or 3600, fcntl.flock, (fd, fcntl.LOCK_UN))
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        timer.join()
        os.close(fd)


@posix_only
def test_a_second_command_never_carries_a_run_on_without_the_lock(rec, tmp_path):
    rec(dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT)
    live = SimpleNamespace()
    with _another_command():
        for work in (lambda: recovery.resume(live), lambda: recovery.abandon(live),
                     lambda: activation_archive.finish(live)):
            with pytest.raises(freezer.FreezeRefused) as refused:
                work()
            assert refused.value.code == "running"
    with _another_command(0.3), ds.running():      # one that ends is waited for
        assert ds._alive()
