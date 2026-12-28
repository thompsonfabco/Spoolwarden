"""Overview device names require authority on this request, even with a warm status cache."""

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, helper, setup_code, setup_page, status
from spoolwarden.profiles import builds
from spoolwarden.enterprise import policy, rbac, sessions, users
from spoolwarden.setup_console import device_tab
from test_enterprise_users_sessions import enterprise_env  # noqa: F401

BASE = "https://workshop-hub:8710"  # the Hub's address, also sent as the Origin
PATH = "/setup/api/overview"  # the Overview route
CODE = "24681357"  # the setup code that grants the names
COUNT = "2 devices are out of date."  # the device warning without a grant: the count alone
NAMED = "2 devices are out of date: Orchard phone, Desk reader."  # the device warning with a grant: the devices named


def _policy(*, login, fallback):
    rule = policy.load_policy()
    rule["toggles"].update(multiuser_login=login, setup_code_fallback=fallback, local_accounts=True,
                           rbac=True, mfa_require_admins=False)
    policy.save_policy(rule)


@pytest.fixture
def overview(enterprise_env, monkeypatch):
    monkeypatch.setenv("FK_SETUP_RUN", str(enterprise_env / "run"))
    setup_code.write(CODE)
    _policy(login=False, fallback=False)
    monkeypatch.setattr(device_tab, "rows", lambda: [
        {"kind": "phone", "name": "Orchard\nphone", "out_of_date": True},
        {"kind": "reader", "name": "Desk\nreader", "out_of_date": True},
    ])
    # Skip unrelated service probes while retaining the real warning builder and cache.
    monkeypatch.setattr(status, "collect", lambda *args: [status.device_warning()])
    page = setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"})
    app = Starlette(routes=page.routes())
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 5000)) as hub:
        hub.headers.update({"Origin": BASE})
        yield hub, page


def _private(text):
    assert "Orchard" not in text and "Desk" not in text
    assert CODE not in text and "grant_ref" not in text


def _warning(response, expected):
    assert response.status_code == 200, response.text
    assert CODE not in response.text and "grant_ref" not in response.text
    if expected == COUNT:
        _private(response.text)
    row, = response.json()["rows"]
    assert row["key"] == "devices.out-of-date"
    assert row["text"] == expected
    assert row["device_count"] == 2
    if expected == COUNT:
        assert "device_names" not in row
    else:
        assert row["device_names"] == ["Orchard phone", "Desk reader"]
    return row


def test_valid_code_names_both_devices(overview):
    hub, page = overview
    locked = _warning(hub.get(PATH), COUNT)
    assert not hub.cookies
    _warning(hub.post(PATH, json={"code": CODE}), NAMED)
    # Pairing state changes the cache stamp. Inspect the POST entry before GET can replace it.
    _private(str(page.overview_cache.value))
    assert page.overview_cache.value[0]["text"] == COUNT
    assert _warning(hub.get(PATH), COUNT) == locked


@pytest.mark.parametrize("case", ["lower", "missing-level", "missing-reference", "wrong-client", "unavailable"])
def test_grant_must_be_explicit_and_valid_for_this_client(overview, case, caplog):
    hub, page = overview
    calls = []
    references = []

    def transport(req):
        calls.append(req["op"])
        if req["op"] != "check":
            return helper.handle(req)
        if case == "wrong-client":
            req = {**req, "client": "192.0.2.87"}
        reply = helper.handle(req)
        references.append(reply["grant_ref"])
        if case == "lower":
            reply["admin_level"] = False
        elif case == "missing-level":
            del reply["admin_level"]
        elif case == "missing-reference":
            del reply["grant_ref"]
        elif case == "unavailable":
            return {"ok": True, "db_unavailable": True}
        return reply

    page.helper = transport
    response = hub.post(PATH, json={"code": CODE})
    assert calls == ["station_pairing", "check"]
    if case == "wrong-client":
        assert response.status_code == 401
    elif case == "unavailable":
        assert response.status_code == 503
        assert response.json()["code"] == "ent_db_unavailable"
    else:
        _warning(response, COUNT)
    locked = hub.get(PATH)
    _warning(locked, COUNT)
    observed = response.text + locked.text + str(page.overview_cache.value) + caplog.text
    _private(observed)
    assert references[0] not in observed


def test_wrong_code_stops_at_station_pairing(overview):
    hub, page = overview
    calls = []

    def transport(req):
        calls.append(req["op"])
        return helper.handle(req)

    page.helper = transport
    response = hub.post(PATH, json={"code": "00000000"})
    assert response.status_code == 403
    assert calls == ["station_pairing"]
    _private(response.text)


def test_pre_admin_fallback_respects_policy(overview):
    hub, _ = overview
    _policy(login=True, fallback=True)
    _warning(hub.post(PATH, json={"code": CODE}), NAMED)
    _policy(login=True, fallback=False)
    denied = hub.post(PATH, json={"code": CODE})
    assert denied.status_code == 401
    assert denied.json()["login_required"] is True
    _private(denied.text)


def test_signed_in_station_operator_cannot_elevate_with_code(overview):
    hub, _ = overview
    _policy(login=True, fallback=False)
    rbac.create_role("station_operator", "Station operator", sections={"spools": rbac.RO},
                     functions={"devices.stations": rbac.RW})
    operator = users.create_user("station-operator", "station_operator", password="workshop-pass-12345")
    enterprise_seal.enrol_totp(operator["id"])
    token, _ = enterprise_seal.mint_test_session(operator, mfa_satisfied=True, seal=True)
    hub.cookies.set(sessions.SESSION_COOKIE, token)
    _warning(hub.post(PATH, json={"code": CODE}), COUNT)


@pytest.mark.parametrize("store", ["C17", "C18"])
@pytest.mark.parametrize("surface", ["locked", "whole", "summary"])
@pytest.mark.parametrize("outdated", [True, False])
def test_warm_device_checks_follow_refusal_and_recovery(overview, monkeypatch, store, surface, outdated):
    from spoolwarden import datastore_mode as dm

    hub, page = overview
    devices = device_tab.rows()
    collecting = []
    sealed = False
    guard = dm.guard_store

    def check(code, *args, **kwargs):
        if sealed and code == store:
            raise dm.DatastoreRefused("sealed_source", "/private/reader-secret")
        return guard(code, *args, **kwargs)

    def collect(*args):
        collecting.append(True)
        rows = [status.Row(status.OK, "Other check", key="other")]
        if warning := status.device_warning():
            rows.append(warning)
        return rows

    def read():
        return hub.post(PATH, json={"code": CODE}) if surface == "whole" else hub.get(PATH)

    monkeypatch.setattr(dm, "guard_store", check)
    monkeypatch.setattr(status, "collect", collect)
    monkeypatch.setattr(device_tab, "rows", lambda: devices if outdated else [])
    page.overview_cache.ttl = 60
    before = read()
    assert before.status_code == 200
    assert len(before.json()["rows"]) == 1 + int(outdated)
    assert ("Orchard" in before.text) == (outdated and surface == "whole")
    _private(str(page.overview_cache.value))

    sealed = True
    if surface == "summary":
        monkeypatch.setattr(page, "_state_body", lambda **kw: {
            "devices": [], "readers": {"list": []}, "printers": {"list": []}, "mode": "custom",
        })
        assert page._state()["summaries"]["overview"] == "1 need a look"
    else:
        response = read()
        assert response.status_code == 200
        _private(response.text)
        assert response.json()["rows"] == page.overview_cache.value
    assert len(collecting) == 1
    other, failed = page.overview_cache.value
    assert other["key"] == "other"
    _assert_device_refusal(failed)
    sealed = False
    outdated = True
    recovered = hub.post(PATH, json={"code": CODE})
    assert recovered.status_code == 200 and NAMED in recovered.text
    assert recovered.json()["rows"][1]["device_names"] == ["Orchard phone", "Desk reader"]
    assert len(collecting) == 2
    _private(str(page.overview_cache.value))
    assert page.overview_cache.value[1]["text"] == COUNT
    assert page.overview_cache.value[1]["device_count"] == 2
    assert "device_names" not in page.overview_cache.value[1]
    _private(hub.get(PATH).text)


def _assert_device_refusal(row):
    from spoolwarden import datastore_mode as dm

    assert set(row) == {"key", "state", "text", "fix", "action", "group"}
    assert row["key"] == "devices.out-of-date" and row["group"] == "Devices"
    assert row["state"] == status.FAIL and "sealed_source" in row["text"]
    assert row["fix"] == dm.ACTIONS["sealed_source"]
    assert "reader-secret" not in str(row)
    _private(str(row))


@pytest.mark.parametrize("store", ["C17", "C18"])
@pytest.mark.parametrize("during", ["count", "names"])
def test_refusal_during_collection_is_never_enriched(overview, monkeypatch, store, during):
    from spoolwarden import datastore_mode as dm

    hub, page = overview
    warning = status.device_warning
    guard = dm.guard_store
    calls = []
    refused = []

    def check(code, *args, **kwargs):
        if code == store and not refused and len(calls) == 1 + int(during == "names"):
            refused.append(code)
            raise dm.DatastoreRefused("sealed_source", "/private/reader-secret")
        return guard(code, *args, **kwargs)

    def guarded(**kwargs):
        calls.append(kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(dm, "guard_store", check)
            return warning(**kwargs)

    def collect(*args):
        try:
            return [status.device_warning()]
        except dm.DatastoreRefused as exc:
            return [status._refusal_row(exc, "devices.out-of-date", "Devices")]

    monkeypatch.setattr(status, "collect", collect)
    monkeypatch.setattr(status, "device_warning", guarded)
    response = hub.post(PATH, json={"code": CODE})
    assert response.status_code == 200
    row, = response.json()["rows"]
    _assert_device_refusal(row)
    assert refused == [store] and len(calls) == 1 + int(during == "names")
    _private(str(page.overview_cache.value))
    _warning(hub.post(PATH, json={"code": CODE}), NAMED)
    assert calls[-2:] == [{}, {"paired": True, "readers": True}]


def test_a_silent_sync_pc_is_named_only_with_authority(overview, monkeypatch):
    hub, page = overview
    real = builds.status
    wait = {"at": 1000.0, "ok": False, "error": builds.WAIT_LIVE, "wait": "presets_wait_stale", "wait_pc": "Orchard PC",
            "wait_since": "2026-11-02T12:00:00Z"}
    monkeypatch.setattr(builds, "status", lambda: {**real(), "last_attempt": wait})
    cfg = config.load()
    cfg["modules"]["presets"] = True
    config.save(cfg)
    monkeypatch.setattr(status, "collect", lambda *args: [r for r in status.profile_rows()
                                                          if r.key == "slicer-presets.build"])

    def told(response):
        assert response.status_code == 200, response.text
        return response.text

    assert "Orchard" not in told(hub.get(PATH)) and "Orchard" not in told(hub.get("/setup/api/presets"))
    assert "Waiting for Orchard PC:" in told(hub.post(PATH, json={"code": CODE}))
    assert "Orchard PC" in told(hub.get("/setup/api/presets", headers={"X-Setup-Code": CODE}))
    assert "Orchard" not in told(hub.get(PATH)) and "Orchard" not in str(page.overview_cache.value)
