"""The compatible inventory API on the printer listener: the recorded answers of the pinned fixture release are
replayed against a native store holding the same data, and the access rules of printers and listed clients are checked."""
import asyncio
import json
import queue
import sqlite3
import sys
import threading
import time
import types
from contextlib import ExitStack, closing
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from spoolwarden import inventory_api_clients as api_clients, inventory_meta
from spoolwarden import moonraker_takeover as takeover, native_inventory_service as service
from spoolwarden.inventory_database import import_inventory
from spoolwarden.native_inventory_service import create_app

API = "/api/v1"    # the route prefix of the listener
CONTRACT = json.loads((Path(__file__).parent / "data" / "compat_api_v027_contract.json").read_text(encoding="utf-8"))   # the recorded answers
STEPS = CONTRACT["steps"]    # the recorded requests, in the order they were made
HOST = f"http://print-hub.home.arpa:{takeover.PORT}"    # what a client sends as its host
PRINTER, PRINTER_RW, PRINTER_RO = "192.168.50.18", "192.168.50.19", "192.168.50.20"    # registered printers; the last two are also listed clients
WRITER, READER, OUTSIDER = "192.168.50.21", "192.168.50.22", "192.168.50.90"    # a read-write client, a read client, an unlisted address
LIST = api_clients.ClientList("0.0.0.0", (    # the client list of the tests
    api_clients.Client(WRITER, "Label tool", "read-write"), api_clients.Client(READER, "Dashboard", "read"),
    api_clients.Client(PRINTER_RW, "Printer tool", "read-write"), api_clients.Client(PRINTER_RO, "Printer view", "read")))
PRINTER_NET, PRINTER_EXACT, PEER_NET = "192.168.60.18", "192.168.60.19", "192.168.60.30"    # printers inside a read-write network; the second also has its own entry; a non-printer in it
NET_LIST = api_clients.ClientList("0.0.0.0", (    # a read-write network that covers both printers, and one exact entry
    api_clients.Client("192.168.60.0/24", "Label tools", "read-write"),
    api_clients.Client(PRINTER_EXACT, "Printer tool", "read-write")))
SPARE_NET = "192.168.70.{}"    # peers of a read network, one address each: the non-printer holders of event sockets


def _seed(path, meta):
    seed = CONTRACT["seed"]
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=seed["vendors"], filaments=seed["filaments"],
                         spools=[{k: v for k, v in row.items() if k not in ("remaining_length", "used_length")}
                                 for row in seed["spools"]])
    inventory_meta.create(meta)
    with closing(inventory_meta.open_meta(meta, write=True)) as db:
        inventory_meta.import_fields(db, [field for rows in seed["fields"].values() for field in rows])
        inventory_meta.set_currency(db, json.loads(seed["currency"]["value"]))


def _hub(tmp_path, *, edits=False, armed=True, printers=(PRINTER, PRINTER_RW, PRINTER_RO), clients=LIST):
    path, meta, policy = tmp_path / "inventory.db", tmp_path / "inventory-meta.db", tmp_path / "policy.json"
    _seed(path, meta)
    policy.write_text(json.dumps({"bind": "0.0.0.0", "clients": list(printers), "armed": armed}), encoding="utf-8")
    return path, create_app(path, legacy_policy=policy, meta=meta, printer_edits=lambda: edits,
                            api_clients=lambda: clients)


def _snapshot(path, meta):
    with closing(sqlite3.connect(path)) as db:
        rows = [db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall() for table in ("vendor", "filament", "spool")]
    with closing(inventory_meta.open_meta(meta)) as db:
        rows.append(db.execute("SELECT * FROM setting").fetchall() + db.execute("SELECT * FROM field").fetchall())
    return rows


def _at(method, path, nth=0):
    return [i for i, step in enumerate(STEPS) if step["method"] == method and step["path"] == path][nth]


UNKNOWN = next(step for step in STEPS if (step["method"], step["path"]) == ("GET", "/nothing"))    # how the fixture answers an unknown path
# Where the Hub answers differently from the fixture on purpose: step index -> what it answers and why.
DEVIATIONS = {
    _at("GET", "/info"): {"body": False},     # the Hub names itself
    _at("GET", "/setting/"): {"status": 404, "body": False},     # only a named setting is served
    _at("GET", "/article-number"): {"status": 404, "body": False},     # not part of the served scope
    _at("POST", "/setting/currency", 4): {"status": 422, "body": False},     # a currency is a three-letter code
    _at("DELETE", "/filament/3"): {"status": 409, "body": False},     # D11 and the 7913 rules: in use is a conflict
    _at("DELETE", "/vendor/4"): {"status": 409, "body": False},     # a vendor in use is not deleted
    _at("GET", "/spool/11"): {"status": 200, "body": False},     # a deleted spool is archived (D11), still readable
    _at("GET", "/spool?allow_archived=true&sort=id:asc", 1): {"ids": [*range(1, 12)], "total": "11"},    # the archived spool stays
    _at("GET", "/vendor", 3): {"ids": [1, 2, 4, 5], "total": "4"},     # the vendor in use was kept
    _at("GET", "/filament/3"): {"body": False},     # its vendor was kept, so it still names one
}
# Spools whose weights the Hub keeps within the initial weight (F26) where the fixture keeps more: spool id -> first
# step from which their used weight is not compared.
NORMALIZED = {7: 0, 6: _at("PUT", "/spool/6/measure", 1)}


def _shape(want, got, where, loose=()):
    assert set(got) == set(want), (where, sorted(set(got) ^ set(want)))
    for key in ("filament", "vendor"):
        if isinstance(want.get(key), dict):
            _shape(want[key], got[key], where + "." + key, loose)
    for key in ("used_weight", "remaining_weight"):
        if key in want and not ("filament" in want and want["id"] in loose):
            assert got[key] == pytest.approx(want[key], abs=1e-3), (where, key)


def _check(index, step, reply):
    rule = DEVIATIONS.get(index, {})
    if step.get("mirror"):
        want = {"status": UNKNOWN["status"], "total": None, "body": UNKNOWN["body"]}
    else:
        want = {"status": step["status"], "total": step["total"], "body": step["body"]}
    if "status" in rule:
        want["status"] = rule["status"]
    where = f"{index} {step['method']} {step['path']}"
    assert reply.status_code == want["status"], (where, reply.text[:200])
    assert reply.headers.get("x-total-count") == rule.get("total", want["total"]), where
    if rule.get("body") is False:
        return
    body, expected = reply.json(), want["body"]
    loose = {spool for spool, first in NORMALIZED.items() if index >= first}
    if isinstance(expected, list) and expected and isinstance(expected[0], dict) and "id" in expected[0]:
        assert [row["id"] for row in body] == rule.get("ids", [row["id"] for row in expected]), where
        if "ids" not in rule:
            for row, wanted in zip(body, expected):
                _shape(wanted, row, where, loose)
    elif isinstance(expected, list) and step["path"].startswith("/field/"):
        got = {row["key"]: row for row in body}      # field definitions: the fixture's own, plus the Hub's built-in ones
        assert set(row["key"] for row in expected) <= set(got), where
        for wanted in expected:
            assert set(got[wanted["key"]]) == set(wanted), (where, wanted["key"])
    elif isinstance(expected, list):
        assert body == expected, where
    elif isinstance(expected, dict) and "id" in expected:
        assert body["id"] == expected["id"], where
        _shape(expected, body, where, loose)
    elif isinstance(expected, dict):
        assert set(body) == set(expected), where


def test_the_hub_answers_the_recorded_requests_like_the_fixture(tmp_path):
    path, app = _hub(tmp_path)
    with TestClient(app, base_url=HOST, client=(WRITER, 4000)) as client:
        for index, step in enumerate(STEPS):
            kwargs = {} if "request" not in step else {"json": step["request"]}
            reply = client.request(step["method"], API + step["path"], **kwargs)
            _check(index, step, reply)


def test_every_recorded_route_class_is_replayed():
    paths = {step["path"].split("?")[0].split("/")[1] for step in STEPS}
    assert {"spool", "filament", "vendor", "location", "material", "lot-number", "field", "setting", "info",
            "health"} <= paths
    assert {step["method"] for step in STEPS} == {"GET", "POST", "PATCH", "PUT", "DELETE"}


def _spool_body():
    return {"filament_id": 1, "initial_weight": 500, "used_weight": 900}


def test_unlisted_and_read_only_peers_are_refused_and_the_store_is_unchanged(tmp_path):
    path, app = _hub(tmp_path)
    before = _snapshot(path, tmp_path / "inventory-meta.db")
    writes = (("POST", "/spool", _spool_body()), ("PATCH", "/spool/1", {"location": "x"}), ("DELETE", "/spool/1", None),
              ("PUT", "/spool/1/use", {"use_weight": 5}), ("PUT", "/spool/1/measure", {"weight": 500}),
              ("POST", "/vendor", {"name": "x"}), ("PATCH", "/filament/1", {"name": "x"}),
              ("POST", "/field/spool/shelf", {"field_type": "text"}), ("POST", "/setting/currency", "\"USD\""))
    with TestClient(app, base_url=HOST, client=(OUTSIDER, 4000)) as outsider:
        assert outsider.get(API + "/spool").status_code == 403
        for method, target, body in writes:
            assert outsider.request(method, API + target, json=body).status_code == 403, (method, target)
    with TestClient(app, base_url=HOST, client=(READER, 4000)) as reader:
        assert reader.get(API + "/spool").status_code == 200
        assert reader.get(API + "/spool/1").json()["filament"]["vendor"]["name"] == "E2E Vendor A"
        for method, target, body in writes:
            assert reader.request(method, API + target, json=body).status_code == 403, (method, target)
        assert reader.post(API + "/backup", json={}).status_code == 404       # out of scope, not a refusal
        assert reader.get(API + "/spool", headers={"Origin": HOST}).status_code == 403
    assert _snapshot(path, tmp_path / "inventory-meta.db") == before


def test_a_policy_that_is_not_armed_serves_nobody(tmp_path):
    path, app = _hub(tmp_path, armed=False)
    for host in (WRITER, READER, PRINTER):
        with TestClient(app, base_url=HOST, client=(host, 4000)) as client:
            assert client.get(API + "/spool").status_code == 503
            assert client.post(API + "/vendor", json={"name": "x"}).status_code == 503


def test_normalization_is_visible_in_the_response(tmp_path):
    path, app = _hub(tmp_path)
    with TestClient(app, base_url=HOST, client=(WRITER, 4000)) as client:
        made = client.post(API + "/spool", json=_spool_body())
        assert made.status_code == 200
        spool = made.json()
        assert (spool["initial_weight"], spool["used_weight"], spool["remaining_weight"]) == (500, 500, 0)
        assert client.get(f"{API}/spool/{spool['id']}").json()["used_weight"] == 500
        patched = client.patch(f"{API}/spool/{spool['id']}", json={"used_weight": 2000}).json()
        assert (patched["used_weight"], patched["remaining_weight"]) == (500, 0)
        measured = client.put(f"{API}/spool/{spool['id']}/measure", json={"weight": 100}).json()
        assert (measured["used_weight"], measured["remaining_weight"]) == (500, 0)


@pytest.mark.parametrize("name", ["", "   ", " \t\u2003", None, 5])
@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_blank_vendor_name_never_writes(tmp_path, method, name, monkeypatch):
    from spoolwarden import native_inventory_service

    events = []

    async def capture(listeners, changes, seconds):
        events.extend(changes)

    monkeypatch.setattr(native_inventory_service, "_publish_to", capture)
    path, app = _hub(tmp_path)
    meta = tmp_path / "inventory-meta.db"
    with TestClient(app, base_url=HOST, client=(WRITER, 4000)) as client:
        vendor = client.post(API + "/vendor", json={"name": "Original"}).json()
        url = API + "/vendor"
        if method == "PATCH":
            url += f"/{vendor['id']}"
        assert len(events) == 1
        events.clear()
        before = _snapshot(path, meta)
        response = client.request(method, url, json={"name": name, "comment": "must not persist"})
        assert events == []
        assert response.status_code == 422
        assert _snapshot(path, meta) == before


def test_a_new_record_has_what_clients_expect_of_it(tmp_path):
    path, app = _hub(tmp_path)
    with TestClient(app, base_url=HOST, client=(WRITER, 4000)) as client:
        vendor = client.post(API + "/vendor", json={"name": "New", "id": 40, "tags": ["x"], "junk": 1}).json()
        assert vendor["id"] != 40 and set(vendor) == {"id", "name", "registered", "extra"}
        filament = client.post(API + "/filament", json={"name": "F", "density": 1.2, "diameter": 1.75,
                                                        "spool_weight": 140, "vendor_id": vendor["id"]}).json()
        assert {"registered", "extra", "tags"} <= set(filament) and filament["vendor"]["id"] == vendor["id"]
        spool = client.post(API + "/spool", json={"filament_id": filament["id"]}).json()
        assert spool["spool_weight"] == 140 and spool["archived"] is False and spool["tags"] == [] and spool["extra"] == {}
        assert client.post(API + "/vendor", json={}).status_code == 422
        assert client.post(API + "/vendor", json={"name": 5}).status_code == 422
        assert client.post(API + "/filament", json={"name": "x", "density": 1.2}).status_code == 422
        assert client.post(API + "/spool", json={"filament_id": 99}).status_code == 404
        assert client.get(API + "/spool/abc").status_code == 422
        assert client.put(f"{API}/spool/{spool['id']}/use", json={"use_weight": 1, "use_length": 1}).status_code == 400
        assert client.put(f"{API}/spool/{spool['id']}/use", json={}).status_code == 400


def test_filters_sort_and_paging_follow_the_fixture(tmp_path):
    path, app = _hub(tmp_path)
    with TestClient(app, base_url=HOST, client=(READER, 4000)) as client:
        def ids(query):
            reply = client.get(API + query)
            assert reply.status_code == 200, (query, reply.text)
            return [row["id"] for row in reply.json()], reply.headers["x-total-count"]

        assert ids("/spool?filament.name=%22E2E%20PLA%20Red%22") == ([1, 2], "2")
        assert ids("/spool?filament.name=%22e2e%20pla%20red%22") == ([], "0")      # quoted: exact, same case
        assert ids("/spool?filament.name=pla,petg") == ([1, 2, 3, 4], "4")
        assert ids("/spool?location=") == ([4], "1")                                # empty: has no location
        assert ids("/spool?filament.vendor.id=1,2&limit=2&offset=1&sort=id:desc") == ([3, 2], "4")
        assert ids("/spool?allow_archived=true&sort=location:desc") == ([3, 1, 2, 4, 5], "5")    # empty values last
        assert ids("/spool?vendor_name=vendor%20b") == ([3, 4], "2")
        assert client.get(API + "/spool?sort=nonsense:asc").status_code == 400
        assert client.get(API + "/spool?filament.id=x").status_code == 422
        assert ids("/vendor?name=%22E2E%20Vendor%20B%22") == ([2], "1")
        assert ids("/filament?material=petg") == ([2], "1")


def test_printer_addresses_keep_their_limits_and_clients_add_theirs(tmp_path):
    cases = []      # (peer, switch) pairs: every printer address with and without the D7 switch
    for peer in (PRINTER, PRINTER_RO, PRINTER_RW):
        cases += [(peer, False), (peer, True)]
    for peer, edits in cases:
        folder = tmp_path / f"{peer}-{edits}"
        folder.mkdir()
        path, app = _hub(folder, edits=edits)
        full = peer == PRINTER_RW          # a read-write client may write the whole scope
        with TestClient(app, base_url=HOST, client=(peer, 4000)) as client:
            assert client.get(API + "/spool/1").status_code == 200
            for method, target, body in (("POST", "/spool", {"filament_id": 1}), ("DELETE", "/spool/2", None),
                                         ("PUT", "/spool/1/measure", {"weight": 500}),
                                         ("POST", "/field/spool/shelf", {"field_type": "text"})):
                reply = client.request(method, API + target, json=body)
                assert (reply.status_code == 200) == full, (peer, edits, method, target, reply.status_code)
                if not full:
                    assert reply.status_code == 403
            used = client.put(API + "/spool/1/use", json={"use_length": 100})
            assert used.status_code == 200 and (used.json()["id"] == 1)
            patched = client.patch(API + "/spool/1", json={"location": "Bench"})
            assert patched.status_code == (200 if edits or full else 403), (peer, edits)
        with closing(sqlite3.connect(path)) as db:
            assert (db.execute("SELECT COUNT(*) FROM spool").fetchone()[0] == 5 + (1 if full else 0)), (peer, edits)


UNKNOWN_PATHS = (("GET", "/nonexistent"), ("GET", "/spool/1/nonexistent"), ("GET", "/external/filament"),
                 ("GET", "/setting/"), ("GET", "/export/spools?fmt=csv"))    # recorded in the A1 replay as answered differently by a printer address
OUT_OF_SCOPE = ("/vendor/1", "/filament/1", "/location", "/material")    # served to a listed client, not to a printer address
SAME_ON_BOTH = ("/spool?limit=1&sort=filament.name:asc", "/spool/abc", "/field/bogus", "/spool/9999", "/info", "/health")    # answered by a printer address as by a listed client


def test_a_printer_address_answers_what_it_does_not_serve_like_a_client(tmp_path):
    path, app = _hub(tmp_path)
    with TestClient(app, base_url=HOST, client=(PRINTER, 4000)) as printer,             TestClient(app, base_url=HOST, client=(READER, 4000)) as reader:
        for method, target in UNKNOWN_PATHS:
            got, want = printer.request(method, API + target), reader.request(method, API + target)
            assert (got.status_code, got.json()) == (want.status_code, want.json()) == (404, {"detail": "Not Found"}), (method, target)
        for target in OUT_OF_SCOPE:
            got = printer.get(API + target)
            assert (got.status_code, got.json()) == (404, {"detail": "Not Found"}), target
        for target in SAME_ON_BOTH:
            got, want = printer.get(API + target), reader.get(API + target)
            assert (got.status_code, got.json()) == (want.status_code, want.json()), target
        assert printer.get(API + "/spool?limit=1&sort=filament.name:asc").status_code == 200
        assert printer.get(API + "/spool/abc").status_code == 422
        # what a printer address may not write stays refused (A4)
        assert printer.post(API + "/spool", json={"filament_id": 1}).status_code == 403
        assert printer.delete(API + "/spool/2").status_code == 403
        assert printer.post(API + "/backup", json={}).status_code == 403
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM spool").fetchone()[0] == 5


def test_info_answers_the_version_clients_branch_on(tmp_path):
    path, app = _hub(tmp_path)
    want = STEPS[_at("GET", "/info")]["body"]
    for peer in (PRINTER, WRITER):
        with TestClient(app, base_url=HOST, client=(peer, 4000)) as client:
            info = client.get(API + "/info").json()
            assert info["version"] == want["version"] == "0.27.0" and info["name"] == "Spoolwarden inventory"
            assert tuple(int(part) for part in info["version"].split(".")) >= (0, 16, 0)     # what Fluidd asks before reading the currency
            assert info["db_type"] == "sqlite" and info["debug_mode"] is False
            assert client.get(API + "/setting/currency").status_code == 200       # the call that version makes is served


def test_a_network_entry_never_lets_a_registered_printer_write(tmp_path):
    for peer in (PRINTER_NET, PRINTER_EXACT, PEER_NET):
        for edits in (False, True):
            folder = tmp_path / f"{peer}-{edits}"
            folder.mkdir()
            path, app = _hub(folder, edits=edits, printers=(PRINTER_NET, PRINTER_EXACT), clients=NET_LIST)
            full = peer != PRINTER_NET     # only the exact entry (and a peer that is no printer) writes the whole scope
            with TestClient(app, base_url=HOST, client=(peer, 4000)) as client:
                assert client.get(API + "/spool/1").status_code == 200       # the network entry gives a printer its reads
                for method, target, body in (("POST", "/spool", {"filament_id": 1}), ("DELETE", "/spool/2", None),
                                             ("PUT", "/spool/1/measure", {"weight": 500}),
                                             ("POST", "/field/spool/shelf", {"field_type": "text"})):
                    reply = client.request(method, API + target, json=body)
                    assert (reply.status_code == 200) == full, (peer, edits, method, target, reply.status_code)
                    if not full:
                        assert reply.status_code == 403
                used = client.put(API + "/spool/1/use", json={"use_length": 100})
                assert used.status_code == 200 and used.json()["id"] == 1          # a printer always reports usage
                patched = client.patch(API + "/spool/1", json={"location": "Bench"})
                assert patched.status_code == (200 if edits or full else 403), (peer, edits)
            with closing(sqlite3.connect(path)) as db:
                assert db.execute("SELECT COUNT(*) FROM spool").fetchone()[0] == 5 + (1 if full else 0), (peer, edits)


def _refused(app, peer, kind="spool"):
    """Opening an event socket as `peer` is refused (1008)."""
    with TestClient(app, base_url=HOST, client=(peer, 4000)) as client:
        with pytest.raises(WebSocketDisconnect) as refusal:
            with client.websocket_connect(f"{API}/{kind}"):
                pytest.fail(f"{peer} must not connect")
        assert refusal.value.code == 1008


def _hold(stack, app, peer, kind="spool"):
    """Opens an event socket as `peer` and keeps it open until `stack` closes."""
    client = stack.enter_context(TestClient(app, base_url=HOST, client=(peer, 4000)))
    return stack.enter_context(client.websocket_connect(f"{API}/{kind}"))


def test_one_address_holds_at_most_four_event_sockets(tmp_path):
    path, app = _hub(tmp_path)
    with ExitStack() as stack:
        for kind in ("spool", "filament", "vendor", "spool"):
            _hold(stack, app, READER, kind)
        _refused(app, READER, "vendor")
        _refused(app, READER)
        _hold(stack, app, WRITER)                  # another address is not affected
    with ExitStack() as stack:
        _hold(stack, app, READER)                  # the slots came back when the sockets closed


def test_the_last_eight_event_sockets_are_kept_for_printers_on_the_spool_socket(tmp_path):
    lan = api_clients.ClientList("0.0.0.0", tuple(api_clients.Client(SPARE_NET.format(n), f"Tool {n}", "read") for n in range(1, 16)))
    path, app = _hub(tmp_path, clients=api_clients.ClientList("0.0.0.0", (*LIST.clients, *lan.clients)))
    with ExitStack() as stack:
        for n in range(1, 15):                     # 14 other addresses take 4 each: 56 sockets, the most they may hold together
            for kind in ("spool", "filament", "vendor", "spool"):
                _hold(stack, app, SPARE_NET.format(n), kind)
        _refused(app, SPARE_NET.format(15))
        _refused(app, WRITER, "vendor")
        _refused(app, PRINTER, "vendor")           # a printer's other sockets get no reserved slot
        for _ in range(4):
            _hold(stack, app, PRINTER)             # the printers' spool sockets still fit: 60 open
        for _ in range(4):
            _hold(stack, app, PRINTER_RO)          # 64 open
        _refused(app, PRINTER_RW)                  # all 64 are taken
        _refused(app, SPARE_NET.format(15))


def test_a_hub_with_clients_and_no_printer_serves_its_clients(tmp_path):
    path, app = _hub(tmp_path, printers=())
    with TestClient(app, base_url=HOST, client=(WRITER, 4000)) as client:
        assert client.get(API + "/spool").status_code == 200
        assert client.post(API + "/vendor", json={"name": "Home"}).status_code == 200
    with TestClient(app, base_url=HOST, client=(READER, 4000)) as client:
        assert client.get(API + "/vendor").headers["x-total-count"] == "3"
        assert client.post(API + "/vendor", json={"name": "Home"}).status_code == 403
    with TestClient(app, base_url=HOST, client=(PRINTER, 4000)) as client:
        assert client.get(API + "/spool").status_code == 403         # not listed anywhere
    with TestClient(app, base_url=f"http://localhost:{takeover.PORT}", client=("127.0.0.1", 4000)) as local:
        assert local.get("/_spoolwarden_ready").status_code == 200   # the readiness probe reads the same file


def test_writes_are_capped_and_rate_limited_per_peer(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "time", types.SimpleNamespace(monotonic=lambda: 600.0))      # one fixed minute
    path, app = _hub(tmp_path)
    with TestClient(app, base_url=HOST, client=(WRITER, 4000)) as client:
        big = {"name": "x", "comment": "y" * (service.CLIENT_WRITE_CAP + 10)}
        assert client.post(API + "/vendor", json=big).status_code == 413
        assert client.post(API + "/vendor", content=b"[]", headers={"content-type": "application/json"}).status_code == 422
        assert client.post(API + "/vendor", content=b"{}", headers={"content-type": "text/plain"}).status_code == 415
        codes = {client.patch(API + "/vendor/1", json={"comment": str(n)}).status_code for n in range(260)}
        assert codes == {200, 429}
    with TestClient(app, base_url=HOST, client=(OUTSIDER, 4000)) as other:
        assert other.get(API + "/vendor").status_code == 403


def test_every_kind_has_an_event_socket_and_writes_announce_themselves(tmp_path):
    path, app = _hub(tmp_path)
    makes = {"vendor": ("/vendor", {"name": "WS Vendor"}),
             "filament": ("/filament", {"name": "WS Fil", "density": 1.24, "diameter": 1.75, "weight": 1000}),
             "spool": ("/spool", {"filament_id": 1, "initial_weight": 1000})}
    with TestClient(app, base_url=HOST, client=(WRITER, 4000)) as writer:
        for recorded in CONTRACT["events"]:
            kind = recorded["kind"]
            target, body = makes[kind]
            with writer.websocket_connect(f"{API}/{kind}") as socket:
                made = writer.post(API + target, json=body).json()
                got = [socket.receive_json()]
                writer.patch(f"{API}{target}/{made['id']}", json={"comment": "ws"})
                got.append(socket.receive_json())
                writer.delete(f"{API}{target}/{made['id']}")
                got.append(socket.receive_json())
            assert [m["type"] for m in got] == [step["event"] for step in recorded["steps"]]
            for message, step in zip(got, recorded["steps"]):
                assert set(message) == set(step["message"]) and message["resource"] == kind
                _shape(step["message"]["payload"], message["payload"], kind + " " + step["event"])
    with TestClient(app, base_url=HOST, client=(OUTSIDER, 4000)) as outsider:
        with pytest.raises(WebSocketDisconnect):
            with outsider.websocket_connect(API + "/vendor"):
                pytest.fail("an unlisted address must not connect")
    with TestClient(app, base_url=HOST, client=(READER, 4000)) as reader:
        with reader.websocket_connect(API + "/filament"):
            pass
        with pytest.raises(WebSocketDisconnect):
            with reader.websocket_connect(API + "/filament", headers={"origin": HOST}):
                pytest.fail("a browser origin must not connect")


def test_a_printer_usage_report_reaches_the_spool_socket(tmp_path):
    path, app = _hub(tmp_path)
    with TestClient(app, base_url=HOST, client=(PRINTER, 4000)) as printer:
        with printer.websocket_connect(API + "/spool") as socket:
            assert printer.put(API + "/spool/1/use", json={"use_length": 1000}).json() == {"id": 1}
            message = socket.receive_json()
            assert (message["type"], message["resource"], message["payload"]["id"]) == ("updated", "spool", 1)


def test_the_unit_reads_its_client_list_from_the_credential_and_refuses_to_start_with_nobody(tmp_path, monkeypatch):
    import uvicorn

    path, meta, policy = tmp_path / "inventory.db", tmp_path / "inventory-meta.db", tmp_path / "policy.json"
    _seed(path, meta)
    started = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: started.append((app, options)))

    def start(*extra, env=None):
        monkeypatch.setattr(sys, "argv", ["native-inventory", str(path), "--legacy-policy", str(policy), *extra])
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        if env:
            monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(env))
        service.main()

    listed = tmp_path / "clients.xml"
    listed.write_text(f'<clients bind="0.0.0.0"><client address="{WRITER}" name="Label tool" role="read-write"/></clients>',
                      encoding="utf-8")
    empty_policy = {"bind": "0.0.0.0", "clients": [], "armed": True}
    printers_policy = {"bind": "127.0.0.1", "clients": ["127.0.0.1"], "armed": True}
    policy.write_text(json.dumps(empty_policy), encoding="utf-8")
    with pytest.raises(SystemExit):                       # no printer, no client list: nothing to serve
        start()
    assert not started
    start("--api-clients", str(listed))                    # clients only: bound on the network
    assert started[-1][1]["host"] == "0.0.0.0"
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    (credentials / api_clients.CREDENTIAL).write_bytes(listed.read_bytes())
    start(env=credentials)                                  # the unit's own credential
    assert started[-1][1]["host"] == "0.0.0.0"
    with TestClient(started[-1][0], base_url=HOST, client=(WRITER, 4000)) as client:
        assert client.get(API + "/spool").status_code == 200    # the credential's client is served
    policy.write_text(json.dumps(printers_policy), encoding="utf-8")
    start()                                                 # printers only, no credential: the policy's own bind
    assert started[-1][1]["host"] == "127.0.0.1"


def test_the_client_list_reader_is_cached_and_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "SWITCH_TTL", 0.0)
    file = tmp_path / "clients.xml"
    read = service.clients_from_file(file)
    assert read().clients == ()                              # a missing file admits nobody
    file.write_text(f'<clients bind="0.0.0.0"><client address="{READER}" name="Dashboard" role="read"/></clients>',
                    encoding="utf-8")
    assert read().role_for(READER) == "read"
    file.write_text("<clients", encoding="utf-8")
    assert read().clients == ()                              # a broken file admits nobody
    assert service.clients_from_file(None)().clients == ()


# ---------------------------------------------------------------- a removed client's open event sockets end

WITHOUT_READER = api_clients.ClientList("0.0.0.0", tuple(c for c in LIST.clients if c.address != READER))    # READER removed


class _Clients:
    """The client list of one test, changed or made unreadable while sockets are open."""

    def __init__(self):
        self.held = LIST          # the list as it is now
        self.broken = lambda: False    # whether it cannot be read now
        self.reads = 0            # how often it was asked for

    def __call__(self):
        self.reads += 1
        if self.broken():
            raise OSError("unreadable")
        return self.held


def _peers(tmp_path):
    """(the list, one client of a listener that takes a request's address from its x-peer header): one event loop for
    every peer, as in the service."""
    path, _ = _hub(tmp_path)
    clients = _Clients()
    app = create_app(path, legacy_policy=tmp_path / "policy.json", meta=tmp_path / "inventory-meta.db",
                     printer_edits=lambda: False, api_clients=clients)

    async def by_header(scope, receive, send):
        peer = dict(scope.get("headers", ())).get(b"x-peer")
        if peer is not None:
            scope = {**scope, "client": (peer.decode(), 4000)}
        await app(scope, receive, send)

    return clients, TestClient(by_header, base_url=HOST, client=(WRITER, 4000))


def _listen(stack, client, peer, kind="vendor"):
    return stack.enter_context(client.websocket_connect(f"{API}/{kind}", headers={"x-peer": peer}))


def _next(socket, wait=10):
    """The next thing the listener sent on `socket`, or queue.Empty after `wait` seconds."""
    got = queue.Queue()
    threading.Thread(target=lambda: got.put(socket.receive()), daemon=True).start()
    return got.get(timeout=wait)


def _name(message):
    return json.loads(message["text"])["payload"]["name"]


def _vendor(client, name):
    reply = client.post(API + "/vendor", json={"name": name}, headers={"x-peer": WRITER})
    assert reply.status_code == 200, reply.text


def test_the_next_event_reaches_only_the_clients_still_listed(tmp_path):
    clients, client = _peers(tmp_path)
    with client, ExitStack() as stack:
        removed, kept = _listen(stack, client, READER), _listen(stack, client, WRITER)
        clients.held = WITHOUT_READER
        _vendor(client, "After")
        assert _name(_next(kept)) == "After"
        closed = _next(removed)
        assert (closed["type"], closed.get("code")) == ("websocket.close", 1008)


def test_a_removed_client_without_events_is_closed_and_frees_its_slots(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "EVENT_RECHECK_SECONDS", 0.1, raising=False)
    clients, client = _peers(tmp_path)
    with client, ExitStack() as stack:
        held = [_listen(stack, client, READER) for _ in range(4)]
        clients.held = WITHOUT_READER
        for socket in held:
            assert _next(socket).get("code") == 1008
        clients.held = LIST
        again = [_listen(stack, client, READER) for _ in range(4)]     # the four slots are free again
        _vendor(client, "Back")
        assert [_name(_next(socket)) for socket in again] == ["Back"] * 4


def test_nothing_is_sent_when_the_list_cannot_be_read_at_an_event(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "EVENT_RECHECK_SECONDS", 0.1, raising=False)
    clients, client = _peers(tmp_path)

    def vendors():
        with closing(sqlite3.connect(tmp_path / "inventory.db")) as db:
            return db.execute("SELECT COUNT(*) FROM vendor").fetchone()[0]

    with client, ExitStack() as stack:
        socket = _listen(stack, client, READER)
        clients.broken = lambda: True
        time.sleep(0.5)                  # several timed checks: they close nothing
        clients.broken = lambda: False
        _vendor(client, "Before")
        assert _name(_next(socket)) == "Before"
        before = vendors()
        clients.broken = lambda: vendors() > before      # readable for the write, unreadable once its event is due
        _vendor(client, "Due")
        closed = _next(socket)
        assert (closed["type"], closed.get("code")) == ("websocket.close", 1013)


def test_listed_clients_and_printers_lose_no_event_over_the_timed_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "EVENT_RECHECK_SECONDS", 0.1, raising=False)
    clients, client = _peers(tmp_path)
    with client, ExitStack() as stack:
        printer, listed = _listen(stack, client, PRINTER, "spool"), _listen(stack, client, READER, "spool")
        for n in range(1, 4):
            time.sleep(0.35)
            reply = client.put(API + "/spool/1/use", json={"use_length": 100}, headers={"x-peer": PRINTER})
            assert reply.status_code == 200, reply.text
            for socket in (printer, listed):
                assert json.loads(_next(socket)["text"])["resource"] == "spool", n


def test_one_batch_asks_once_for_an_address_with_several_sockets(tmp_path):
    clients, client = _peers(tmp_path)
    with client, ExitStack() as stack:
        sockets = [_listen(stack, client, READER) for _ in range(4)]
        before = clients.reads
        _vendor(client, "One")
        assert [_name(_next(socket)) for socket in sockets] == ["One"] * 4
        assert clients.reads - before == 3       # the write's admission, again after its body, once for the four sockets


def test_a_socket_that_does_not_take_its_close_does_not_hold_up_the_write(tmp_path, monkeypatch):
    async def never(self, code=1000, reason=None):
        await asyncio.sleep(60)

    monkeypatch.setattr(service, "EVENT_SEND_SECONDS", 0.5)
    clients, client = _peers(tmp_path)
    with client, ExitStack() as stack:
        _listen(stack, client, READER)
        kept = _listen(stack, client, WRITER)
        clients.held = WITHOUT_READER
        monkeypatch.setattr(WebSocket, "close", never)
        started = time.monotonic()
        _vendor(client, "Stuck")
        assert time.monotonic() - started < 5
        assert _name(_next(kept)) == "Stuck"
