"""Under multi-user login a background job's log in Service logs is for the people who may start that job, and for nobody else.

Real routes, real root helper and real sessions on PostgreSQL. What the log holds is in test_setup_job_service_log.py."""
from __future__ import annotations

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, pairing, setup_page
from spoolwarden import helper as setup_helper
from spoolwarden.enterprise import rbac, sessions, users
from spoolwarden.enterprise.auth import helper_client
from test_enterprise_ciso_regression import _enable_enterprise_policy

HUB = "https://workshop-hub:8710"      # the address the page is opened at
PASSWORD = "Pq2-harbor-maple-73"       # for the accounts of this file


@pytest.fixture(autouse=True)
def hub_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True, "server": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    sessions.clear_rate_limits()
    _enable_enterprise_policy(multiuser_login=True)
    yield
    helper_client.set_transport(None)
    sessions.clear_rate_limits()


def _sign_in(role: str, rights: dict | None = None) -> tuple[TestClient, str]:
    """(the page's client, the session) of a new account with `role`, made with `rights` when they are given."""
    if rights is not None:
        rbac.create_role(role, role, {}, rights)
    user = users.create_user("u_" + role, role, password=PASSWORD)
    enterprise_seal.enrol_totp(user["id"])      # a session the Hub has confirmed needs no code
    token, _ = enterprise_seal.mint_test_session(user, mfa_satisfied=True, seal=True)
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    c = TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234), base_url=HUB)
    c.cookies.set(sessions.SESSION_COOKIE, token)
    return c, token


def _seen(c) -> set[str]:
    r = c.get("/setup/api/job/units")
    assert r.status_code == 200, r.text
    return {setup_helper._jobs.job_of_unit(u) for u in r.json()["units"]}


def _page(c, name: str) -> int:
    return c.post("/setup/api/job/unit", headers={"Origin": HUB}, json={"unit": setup_helper.job_unit(name)}).status_code


def _helper(token: str, name: str) -> int:
    """The root helper asked directly, past the page's own check."""
    return setup_helper.handle({"op": "journal", "unit": setup_helper.job_unit(name), "enterprise_session": token, "client": "127.0.0.1"})["status"]


CASES = {      # the rights of a role -> the jobs it may start, and some it may not
    "logs": ({"system.logs": rbac.RW}, {"report", "remote_issue"}, {"backup", "update", "apply", "klipper_compat"}),
    "backups": ({"system.backups": rbac.RW}, {"backup"}, {"restore", "update", "report", "apply", "inventory_old_data_remove"}),
    "backups_read": ({"system.backups": rbac.RO, "system.logs": rbac.RW}, {"report"}, {"backup"}),
    "settings": ({"system.settings": rbac.RW}, {"apply", "port_change", "local_intake_share"}, {"check", "backup", "reader_setup"}),
    "features": ({"system.features": rbac.RW}, {"apply", "check", "local_intake_plan", "local_intake_share"},
                 {"klipper_compat", "inventory_import_url", "restore", "backup", "port_change"}),
    "stations": ({"devices.stations": rbac.RW}, {"station_pair"}, {"reader_setup", "apply", "local_intake_share"}),
    "flash": ({"devices.stations": rbac.RW, "devices.flash": rbac.RW}, {"reader_setup", "station_pair"}, {"apply"}),
}


@pytest.mark.parametrize("case", CASES)
def test_a_jobs_log_is_for_those_who_may_start_the_job(case):
    rights, may, may_not = CASES[case]
    c, token = _sign_in(case, rights)
    seen = _seen(c)
    assert may <= seen and not may_not & seen, seen
    for name in may:
        assert (_page(c, name), _helper(token, name)) == (200, 200), name
    for name in may_not:
        assert (_page(c, name), _helper(token, name)) == (403, 403), name


def test_the_right_to_the_services_logs_stays_apart_from_the_jobs():
    service = setup_helper.journal_units(config.load())[0]
    c, _ = _sign_in("backups", {"system.backups": rbac.RW})
    assert c.get("/setup/api/logs/units").status_code == 403
    assert c.post("/setup/api/logs", headers={"Origin": HUB}, json={"unit": service}).status_code == 403
    c, _ = _sign_in("logs", {"system.logs": rbac.RW})
    assert c.post("/setup/api/logs", headers={"Origin": HUB}, json={"unit": service}).status_code == 200
    assert c.post("/setup/api/logs", headers={"Origin": HUB}, json={"unit": setup_helper.job_unit("backup")}).status_code == 400


def test_a_refused_read_is_recorded_as_the_services_logs_refusal_is(monkeypatch):
    from spoolwarden import event_sink
    c, _ = _sign_in("backups", {"system.backups": rbac.RW})
    denied = []      # the recorded refusals: (what was asked for, who asked, the details)
    monkeypatch.setattr(event_sink, "emit", lambda kind, what, details=None, actor=None, **kw: denied.append((what, actor, details)) if kind == "auth.denied" else None)
    service = setup_helper.journal_units(config.load())[0]
    assert c.post("/setup/api/logs", headers={"Origin": HUB}, json={"unit": service}).status_code == 403
    assert _page(c, "update") == 403 and _page(c, "backup") == 200
    assert len(denied) == 2, denied
    (what, who, details), other = denied
    path = "/setup/api/job/unit"
    assert other == ({**what, "id": path}, who, {**details, "path": path}) and who["id"] == "u_backups", denied


def test_the_administrator_reads_every_job_and_a_viewer_or_nobody_none():
    c, token = _sign_in("administrator")
    assert _seen(c) == set(setup_helper.JOBS)
    assert all((_page(c, n), _helper(token, n)) == (200, 200) for n in ("klipper_compat", "restore", "backup"))
    c, token = _sign_in("viewer")
    assert _seen(c) == set() and (_page(c, "backup"), _helper(token, "backup")) == (403, 403)
    c.cookies.clear()
    assert c.get("/setup/api/job/units").status_code in (401, 403) and _page(c, "backup") in (401, 403)


def test_the_policys_stronger_sign_in_is_asked_for_here_too(monkeypatch):
    from spoolwarden.enterprise.auth import signin
    c, _ = _sign_in("backups", {"system.backups": rbac.RW})
    monkeypatch.setattr(signin, "step_up_requirement", lambda fn, level, principal, pol:
                        {"required_aal": 2, "max_age_s": 300, "pending_ref": "x", "options": []} if fn == "system.backups" else None)
    r = c.post("/setup/api/job/unit", headers={"Origin": HUB}, json={"unit": setup_helper.job_unit("backup")})
    assert r.status_code == 403 and r.json()["error"] == "step_up_required", r.text
