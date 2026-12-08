"""Audit capture on PostgreSQL: the command line's pairing writes its changes as the service (RG-011), a refused restore
reaches the trail (RG-012), the drain keeps what is refused for now (RG-038), an event whose store cannot be chosen is
spooled (RG-039), a database refusal of a Kit API request is an event naming the caller (RG-056), and event reads are
bounded (RG-036, RG-040)."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import enterprise_seal
import pytest
from starlette.testclient import TestClient

from spoolwarden import alerts_api, api, config, event_sink, events, pairing, setup_code, helper as setup_helper
from spoolwarden.events import sink as events_sink
from spoolwarden.helper import ops_enterprise_policy
from spoolwarden.api import create_app, middleware as api_middleware
from spoolwarden.enterprise import policy, secrets_store, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import audit_spool, health, render, restore
from spoolwarden.enterprise.store import errors as store_errors
from spoolwarden.enterprise.store.repos import events as events_repo
from spoolwarden.inventory_client import InventoryClient
from spoolwarden.web.slots import CLI_DEVICE

CODE = "24681357"
DUMP_SHA = "ab" * 32


@pytest.fixture(autouse=True)
def _lead_columns(pg_role_conn):
    """The two 0001_base.sql columns and the sw_api column grant this build relies on, added here when the database
    was made without them (they are listed for the lead; a database made with them is left as it is)."""
    with pg_role_conn("postgres", autocommit=True) as su:
        su.execute("ALTER TABLE audit.condition ADD COLUMN IF NOT EXISTS raised_by name NOT NULL DEFAULT session_user")
        su.execute("ALTER TABLE audit.chain_head ADD COLUMN IF NOT EXISTS last_stored_at timestamptz")
        su.execute("GRANT SELECT (key, raised_by) ON audit.condition TO sw_api")


@pytest.fixture
def ent(pg_store, tmp_path, monkeypatch):
    """Enterprise on over the test database, the helper reached in-process, a baseline policy saved."""
    for name in ("state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    etc = Path(os.environ["FK_ETC"])            # where pg_db wrote database.xml (root maintenance reads it)
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    pairing.make_cert("fkhost", [], etc)
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    setup_code.write(CODE)
    secrets_store._load_or_create_kek(create=True)
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    event_sink.set_sink(None)
    setup_helper._REPLY_EVENTS.clear()
    with pg_store["helper"].write.helper() as tx:
        pol = policy._normalize_policy(policy.DEFAULTS)
        pol["toggles"]["admins_local_only"] = False
        ops_enterprise_policy._pg_save_policy(tx, pol, actor_type="installer", actor_id="test", actor_name="test",
                                     reason="test")
    monkeypatch.setattr(audit_spool, "after_service_write", lambda: None)
    try:
        yield pg_store
    finally:
        event_sink.set_sink(None)
        helper_client.set_transport(None)


def _rows(pg_role_conn, sql: str, params=()) -> list[tuple]:
    with pg_role_conn("postgres", autocommit=True) as su:
        with su.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def _spool_files(source: str) -> list[Path]:
    d = audit_spool.spool_dir(source)
    return sorted(p for p in d.iterdir() if p.name.endswith(".xml") and not p.name.startswith(".")) \
        if d.is_dir() else []


def _refused_files(source: str) -> list[Path]:
    d = audit_spool.spool_dir(source)
    return [p for p in d.iterdir() if p.name.endswith(audit_spool.REFUSED_SUFFIX)] if d.is_dir() else []


def _month_name(dt: datetime) -> str:
    return f"event_y{dt.year:04d}m{dt.month:02d}"


# ---------------------------------------------------------------- RG-011

@pytest.fixture
def sm(spoolman_url):
    s = InventoryClient(spoolman_url)
    s.ensure_fields()
    v = s.post("vendor", {"name": "SUNLU"})
    f = s.post("filament", {"name": "PLA+ Grey", "vendor_id": v["id"], "material": "PLA", "color_hex": "8a8c8e"})
    s.sp = s.post("spool", {"filament_id": f["id"], "location": "Rack 1", "remaining_weight": 800})
    return s


def test_a_command_line_spool_change_is_stored_and_written_by_the_service(ent, sm, pg_role_conn):
    """B-146: the CLI pairing's actor became type `cli`, which api.event_append refuses to every writer but the root
    helper, so every change made through `spoolwarden` lost its event. With Enterprise on it is written as the device
    it is, by the service."""
    event_sink.set_sink(event_sink.StoreSink())
    tok = pairing.redeem_code(pairing.issue(CLI_DEVICE).code)
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    r = c.patch(f"/api/spools/{sm.sp['id']}", headers={"Authorization": f"Bearer {tok}"},
                json={"remaining": 500, "dry_run": False})
    assert r.status_code == 200, r.text
    got = _rows(pg_role_conn, "SELECT kind, actor_type, actor_name, written_by::text FROM audit.event "
                              "WHERE kind LIKE 'spool.%%' AND subject_id = %s", (str(sm.sp["id"]),))
    assert got, "the command line's spool change left no event"
    assert all((t, n, w) == ("device", CLI_DEVICE, "sw_service_w") for _k, t, n, w in got), got


def test_with_enterprise_off_the_command_line_pairing_still_writes_as_cli(monkeypatch, tmp_path):
    monkeypatch.setenv("FK_ETC", str(tmp_path))
    config.save({"placement": {"box_count": 2}, "modules": {}})
    monkeypatch.setattr(api_middleware, "_device_name", lambda device: CLI_DEVICE)
    actor = {"type": "device", "id": "d1"}
    assert api_middleware._actor_name(actor, "d1") == ""
    assert actor == {"type": "cli"}


# ---------------------------------------------------------------- RG-012

def test_a_refused_restore_reaches_the_chained_trail_with_its_dump_hash_and_outcome(ent, pg_role_conn):
    """B-147: the refused restore's audit.restored went to the root spool, and the helper's drain could not append an
    owner-only kind (42501), so it was set aside at every drain. The drain now writes it through the owner connection."""
    from spoolwarden.enterprise.store.restore import steps as restore_steps
    restore_steps._record_refused_restore("the dump would widen access", DUMP_SHA)
    assert len(_spool_files("root")) == 1
    health.run_maintenance(include_drill=False)
    health.run_maintenance(include_drill=False)                # a second pass adds nothing
    assert _spool_files("root") == [] and _refused_files("root") == []
    rows = _rows(pg_role_conn,
                 "SELECT id, value_names, value_values, security, prev_hash, hash, written_by::text "
                 "FROM audit.event WHERE kind = 'audit.restored'")
    assert len(rows) == 1, rows
    eid, names, vals, security, prev_hash, entry_hash, written_by = rows[0]
    values = dict(zip(names, vals))
    assert values["outcome"] == "refused" and values["dump_sha256"] == DUMP_SHA
    assert values["reason"] == "the dump would widen access" and values["spooled"] == "1"
    assert security and entry_hash is not None and written_by == "sw_owner"
    before = _rows(pg_role_conn, "SELECT hash FROM audit.event WHERE security AND id < %s ORDER BY id DESC LIMIT 1",
                   (eid,))
    assert bytes(prev_hash) == (bytes(before[0][0]) if before else bytes(32))
    head = _rows(pg_role_conn, "SELECT chain_id, chain_hash FROM audit.chain_head")
    assert head[0][0] >= eid


# ---------------------------------------------------------------- RG-038

class _Serialization(Exception):
    """A driver error as psycopg raises it for a lost serializable transaction."""
    sqlstate = "40001"


def test_a_spooled_event_refused_for_a_lost_transaction_stays_for_the_next_drain(ent, monkeypatch):
    """B-167: any refusal but "unavailable" set the file aside for good, a serialization failure or deadlock too."""
    audit_spool.spool_event(kind="auth.login_failed", severity="warn",
                            subject={"type": "hub", "id": "auth", "name": "auth"}, actor={"type": "hub"},
                            data={"username": "c2r-1", "reason": "store_down"}, source="service")
    real = events_repo.append_via_api

    def lose(tx, **kw):
        raise store_errors.translate_db_error(_Serialization("could not serialize access"))

    monkeypatch.setattr(events_repo, "append_via_api", lose)
    audit_spool.drain(source="service")
    assert _refused_files("service") == [], "a transient refusal was set aside for good"
    assert len(_spool_files("service")) == 1
    monkeypatch.setattr(events_repo, "append_via_api", real)
    assert audit_spool.drain(source="service") == (1, 0)
    assert _spool_files("service") == []


def test_a_spooled_event_refused_for_a_missing_partition_stays_until_the_partition_exists(ent, pg_role_conn):
    now = datetime.now(timezone.utc)
    current = _month_name(now)
    with pg_role_conn("postgres", autocommit=True) as su:
        su.execute(f"DELETE FROM audit.{current}")
        su.execute(f"DROP TABLE audit.{current}")
    audit_spool.spool_event(kind="auth.login_failed", severity="warn",
                            subject={"type": "hub", "id": "auth", "name": "auth"}, actor={"type": "hub"},
                            data={"username": "c2r-2", "reason": "store_down"}, source="service")
    audit_spool.drain(source="service")
    assert _refused_files("service") == [], "an event refused for a missing partition was set aside for good"
    assert len(_spool_files("service")) == 1
    with pg_role_conn("sw_owner") as owner:
        render.ensure_partitions(owner)
        owner.commit()
    assert audit_spool.drain(source="service") == (1, 0)
    got = _rows(pg_role_conn, "SELECT value_values FROM audit.event WHERE kind = 'auth.login_failed'")
    assert any("c2r-2" in vals for (vals,) in got)


def test_a_spooled_event_refused_for_good_is_set_aside_with_its_kind(ent, pg_role_conn):
    audit_spool.spool_event(kind="auth.login_failed", severity="warn",
                            subject={"type": "hub", "id": "auth", "name": "auth"}, actor={"type": "hub"},
                            data={"username": "c2r-3", "reason": "x" * 5000}, source="service")
    assert audit_spool.drain(source="service") == (0, 1)
    assert len(_refused_files("service")) == 1
    got = _rows(pg_role_conn, "SELECT value_names, value_values FROM audit.event WHERE kind = 'audit.spool_broken'")
    assert [dict(zip(n, v)).get("kind") for n, v in got] == ["auth.login_failed"]


# ---------------------------------------------------------------- RG-039

def test_an_event_whose_store_cannot_be_chosen_goes_to_the_audit_spool(ent, monkeypatch, pg_role_conn):
    """B-168: with the settings unreadable on a Hub with an Enterprise database, `_use_pg` refused the event outside
    StoreSink.write's handler and the sink dropped it with a log line. It now waits in the process's audit spool."""
    real_load = config.load

    def unreadable(*a, **kw):
        raise OSError("settings.xml: input/output error")

    event_sink.set_sink(event_sink.StoreSink())
    monkeypatch.setattr(events_sink, "_USE_PG_LAST", [])           # the process never read them
    monkeypatch.setattr(config, "load", unreadable)
    event_sink.emit("auth.login_failed", {"type": "hub", "id": "auth"}, {"username": "c2r-4", "reason": "bad"})
    monkeypatch.setattr(config, "load", real_load)
    files = _spool_files("root" if events._is_root() else "service")
    assert len(files) == 1, "the event was dropped"
    assert 'kind="auth.login_failed"' in files[0].read_text(encoding="utf-8")
    assert audit_spool.drain(source="root" if events._is_root() else "service") == (1, 0)
    got = _rows(pg_role_conn, "SELECT value_values FROM audit.event WHERE kind = 'auth.login_failed'")
    assert any("c2r-4" in vals for (vals,) in got)


# ---------------------------------------------------------------- RG-056

def test_a_kit_api_request_the_database_refuses_is_an_auth_denied_naming_the_user(ent, monkeypatch, pg_role_conn):
    """B-177 (the Kit API's part): a store PermissionDenied became 401 with no event."""
    event_sink.set_sink(event_sink.StoreSink())
    u = users.create_user("c2r_op", "operator", password="Mv2-copper-meadow-38")
    tok = enterprise_seal.mint_test_session(u, kind="client")[0]

    def refused(**kw):
        raise store_errors.PermissionDenied("permission denied for view event")

    monkeypatch.setattr(alerts_api, "events_answer", refused)
    c = TestClient(create_app(), raise_server_exceptions=False)
    r = c.get("/api/events", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 401, r.text
    got = _rows(pg_role_conn, "SELECT actor_type, actor_id, actor_name, value_names, value_values FROM audit.event "
                              "WHERE kind = 'auth.denied'")
    assert len(got) == 1, got
    atype, aid, aname, names, vals = got[0]
    assert (atype, aid, aname) == ("user", u["id"], "c2r_op")
    assert dict(zip(names, vals)) == {"method": "GET", "path": "/api/events", "required": "database"}


# ---------------------------------------------------------------- RG-036, RG-040

N_EVENTS = 1500
ROWS = 1000                     # events.READ_ROWS_MAX: what one read or one undo check may read


def _fill(pg_role_conn) -> None:
    with pg_role_conn("sw_helper_w", autocommit=True) as helper:
        helper.execute(
            "SELECT api.event_append(NULL, 'spool.moved', 'info', ARRAY['spool', i::text, ''], "
            "ARRAY['device', 'd1', ''], NULL, NULL, ARRAY['before_location', 'after_location'], ARRAY['A', 'B'], NULL) "
            "FROM generate_series(1, %s) AS i", (N_EVENTS,))


@pytest.fixture
def counted(monkeypatch):
    """Every events_repo.read call: (kinds asked, rows returned)."""
    calls: list[tuple[tuple, int]] = []
    real = events_repo.read

    def read(tx, **kw):
        out = real(tx, **kw)
        calls.append((tuple(kw.get("kinds") or ()), len(out)))
        return out

    monkeypatch.setattr(events_repo, "read", read)
    return calls


def test_activity_and_undo_reads_read_a_bounded_number_of_rows(ent, pg_role_conn, counted):
    """B-129: activity=1, include_undo and every get read the whole trail to decide the undo."""
    _fill(pg_role_conn)
    st = events.PgEventStore()

    def rows(undo_check: bool) -> int:          # the undo check asks for the undoable kinds; the page for none
        return sum(n for kinds, n in counted if bool(kinds) == undo_check)

    out = st.read(activity=True, newest=5)
    assert len(out["events"]) == 5 and all("undo" in e for e in out["events"])
    assert rows(False) <= ROWS and rows(True) <= ROWS, counted
    counted.clear()
    st.read(since=0, limit=5, include_undo=True)
    assert rows(False) <= 6 and rows(True) <= ROWS, counted
    counted.clear()
    first = _rows(pg_role_conn, "SELECT min(id) FROM audit.event WHERE kind = 'spool.moved'")[0][0]
    ev = st.get(first)
    assert ev is not None and ev["id"] == first
    assert rows(False) == 0 and rows(True) <= ROWS, counted
    # more later changes than one read holds: the undo is not offered rather than guessed
    assert ev["undo"]["possible"] is False


def test_a_filtered_read_asks_for_full_batches_and_stops_after_a_bounded_number_of_rows(ent, pg_role_conn, counted):
    """B-169: a filtered read with limit=1 asked the database for two rows at a time across the whole trail."""
    _fill(pg_role_conn)
    st = events.PgEventStore()
    out = st.read(since=0, limit=1, subject="spool:no-such-spool")
    assert out["events"] == []
    assert len(counted) <= 2, f"{len(counted)} queries for one filtered read"
    assert sum(n for _, n in counted) <= ROWS
    assert out["next"] < st.last_id()                        # the caller pages on from where the read stopped
    # paging on reaches the end, and a match past the first page is found
    counted.clear()
    out = st.read(since=out["next"], limit=1, subject=f"spool:{N_EVENTS}")
    assert [e["subject"]["id"] for e in out["events"]] == [str(N_EVENTS)]
