"""A printer's recorded idle time goes only to a caller whose production scope holds the printer (migration 0084).

The idle spans are read from the printer's own record, which no row policy covers; the events beside them are not
narrowed by the production scope.
"""
import datetime as dt
from types import SimpleNamespace

import enterprise_seal
import pytest

from spoolwarden import audit_read, config, operating_report, printer_observations, workshop_digest
from spoolwarden.bridge import registry
from spoolwarden.enterprise import users
from spoolwarden.setup_console import printer_care_tab

_PASSWORD = "Kx4-orchid-harbor-52"  # made up, for the made-up accounts
_IDLE = [[400, 1000, "idle"]]  # what both printers' records hold


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    config.save({"modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    monkeypatch.setattr(printer_observations, "intervals", lambda pid: _IDLE)


def _decision(name: str):
    token, _ = enterprise_seal.mint_test_session(users.get_by_username(name), kind="api", auth_method="local")
    return audit_read.decide({"role": "viewer"}, caller=audit_read.caller("user", token))


def _idle(pid: str, decision) -> list:
    start, end = (dt.datetime.fromtimestamp(v, dt.timezone.utc) for v in (0, 3000))
    return printer_observations.scoped_intervals(pid, start, end, decision)


def test_a_member_reads_idle_time_only_of_a_printer_in_his_scope(pg_role_conn):
    users.create_user("member", "viewer", password=_PASSWORD)
    users.create_user("other", "viewer", password=_PASSWORD)
    owner = pg_role_conn("sw_owner", autocommit=True)
    ids = dict(owner.execute("SELECT username,id::text FROM identity.app_user").fetchall())
    su = pg_role_conn("postgres", autocommit=True)
    with su.transaction():
        su.execute("SET LOCAL session_replication_role = replica")  # no enrollment is needed
        for who in ("member", "other"):
            su.execute("INSERT INTO production.printer_profile(printer_id,owner_id,project_id,registry_generation,"
                       "revision) VALUES (%s,%s,'p',0,1)", (f"prn-{who}", ids[who]))
    member = _decision("member")
    # Scope off: every printer of the Hub is everybody's.
    assert _idle("prn-other", member) == _IDLE and _idle("prn-unmapped", member) == _IDLE
    with owner.transaction():
        for who, site in (("member", "north"), ("other", "south")):
            owner.execute("INSERT INTO production.scope_domain VALUES('metal',%s,'project')", (site,))
            owner.execute("INSERT INTO production.scope_project_map VALUES(%s,'p','metal',%s,'project')", (ids[who], site))
        owner.execute("INSERT INTO production.scope_membership VALUES(%s,'metal','north','project','')", (ids["member"],))
        owner.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")
    assert _idle("prn-member", member) == _IDLE
    assert _idle("prn-other", member) == [] and _idle("prn-unmapped", member) == []


def test_withheld_idle_time_leaves_use_and_uptime_unknown(pg_role_conn, monkeypatch):
    users.create_user("member", "viewer", password=_PASSWORD)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction():
        owner.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")  # no printer is in any scope
    monkeypatch.setattr(workshop_digest, "scoped_events", lambda start, end, decision: [
        {"id": 1, "at": 1000, "kind": "print.started", "subject": {"id": "prn"}, "data": {"run": "r"}},
        {"id": 2, "at": 1600, "kind": "print.finished", "subject": {"id": "prn"}, "data": {"run": "r"}}])
    monkeypatch.setattr(operating_report, "_time", lambda ev: ev["at"])
    monkeypatch.setattr(registry, "load", lambda: {"prn": SimpleNamespace(configured=True, family="f", model="m")})
    member = _decision("member")
    start, end = (dt.datetime.fromtimestamp(v, dt.timezone.utc) for v in (0, 3000))
    rows = printer_observations.scoped_intervals("prn", start, end, member)
    assert rows == [[1000, 1600, "busy"]]
    observed, capacity = (printer_observations.heatmap(rows, start, end, 3000, d) for d in ("observed", "capacity"))
    assert [h["utilization"] for h in observed] == [None]
    assert [h["utilization"] for h in capacity] == [600 / 3000]  # busy over the whole time needs no idle time
    assert printer_care_tab.printer_view("prn", member, "7", 3000)["connection"]["uptime"] is None
