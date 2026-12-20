"""The text of the inventory service's refusals stays in the Hub: no error text repeats it, the log keeps its
size only, and one clean sentence (`message`) of a refused change is all that reaches a page or a phone."""
import json
import logging
import sqlite3
from contextlib import closing

import pytest

from fakes.hub_settings import native_at
from spoolwarden import api, config, csv_io, demo, inventory_backends, inventory_meta
from spoolwarden import native_inventory_service as native, pairing, work_admission
from spoolwarden.inventory import admin
from spoolwarden.inventory_backends import CompatibleClient
from spoolwarden.inventory_client import MAINTENANCE_CODE, SAID_CHARS, InventoryClient, InventoryError, refusal_text
from test_ni6_console import app, client, env, inv, post, rec  # noqa: F401 - the Setup page with a fake inventory
from test_spoolman import _stub
from test_t02_endpoint_decisions import PHONE, _check, _listen, inventory  # noqa: F401 - the real built-in inventory

MARK = "STUBTEXT-7f3a"  # text only the service sends
STATUSES = (400, 401, 404, 409, 422, 500, 502, 503)  # refusals of every kind the callers tell apart


@pytest.fixture
def service(monkeypatch):
    """`service(status, body)`: the address of a service that answers every read with them."""
    running = []
    monkeypatch.setattr(demo, "is_on", lambda: False)

    def start(status, body):
        def answer(handler):
            handler.send_response(status)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)

        running.append(_stub(answer))
        return f"http://127.0.0.1:{running[-1].server_port}"

    yield start
    for server in running:
        server.shutdown()
        server.server_close()


def _spools(url):
    InventoryClient(url, timeout=5).get("spool")


def _export(url):
    csv_io.export_csv("inventory-spools", sm=InventoryClient(url, timeout=5))


@pytest.mark.parametrize("read, status", [(_spools, s) for s in STATUSES] + [(_export, s) for s in STATUSES if s != 404])
def test_the_error_names_the_request_and_never_the_body(read, status, service):
    body = json.dumps({"message": f"{MARK} broke", "used_by": 2}).encode()
    with pytest.raises(InventoryError) as error:
        read(service(status, body))
    assert error.value.status == status
    assert f"-> {status}" in str(error.value) and MARK not in str(error.value)
    if read is _spools:
        assert error.value.body["used_by"] == 2


def test_a_contributed_backend_cannot_put_its_text_in_the_error(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    for status in (500, None):
        def refuse(method, path, body, status=status):
            raise InventoryError(f"{MARK} token", status=status, body={"used_by": 2})

        with pytest.raises(InventoryError) as error:
            CompatibleClient("http://inventory", 2, refuse).get("spool")
        assert error.value.status == status and MARK not in str(error.value)
        assert str(error.value).endswith("unreachable" if status is None else "GET spool -> 500")


SECRET = "hunter2-X"  # what a refusal body holds and the log must not
LEAKS = {
    "json": json.dumps({"password": SECRET}),
    "nested": json.dumps({"error": {"api_key": SECRET}}),
    "deep": json.dumps({"detail": [{"loc": ["body"], "input": {"token": {"value": SECRET}}}]}),
    "quoted": json.dumps({"message": json.dumps({"secret": SECRET})}),
    "basic": f"Authorization: Basic {SECRET}",
    "cookie": f"Set-Cookie: session={SECRET}",
    "cut": "x" * 180 + f' "password": "{SECRET}" ' + "x" * 4000,  # across the old limit of 200 characters
    "plain": f"password={SECRET} at 192.0.2.77\nnext line",
    "bare": SECRET,
}  # refusal bodies that hold the secret, each in another form


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
@pytest.mark.parametrize("read, path", [(_spools, "spool"), (_export, "export/spools")],
                         ids=["client", "csv_export"])
@pytest.mark.parametrize("form", LEAKS)
def test_the_log_names_the_request_the_status_and_the_size_only(form, read, path, encoding, service, caplog):
    body = LEAKS[form].encode(encoding)
    with caplog.at_level(logging.DEBUG, "spoolwarden"), pytest.raises(InventoryError):
        read(service(500, body))
    lines = [r for r in caplog.records if r.levelno >= logging.WARNING]
    size = len(body) if read is _spools else min(len(body), 4000)
    assert [r.getMessage() for r in lines] == [f"{refusal_text('GET', path, 500)} ({size} bytes)"]
    written = "".join(r.getMessage() for r in caplog.records).replace("\0", "").replace("\\x00", "")
    assert SECRET not in written and "hunter2" not in written


def test_the_longest_sentence_and_the_count_pass_the_real_client(service):
    for size, shown in ((SAID_CHARS, True), (SAID_CHARS + 1, False)):
        url = service(409, json.dumps({"message": "x" * size, "used_by": 7}).encode())
        with pytest.raises(InventoryError) as error:
            _spools(url)
        assert error.value.body.get("used_by") == 7
        error.value.change = True
        assert (error.value.said == "x" * size) is shown


@pytest.mark.parametrize("status", [200, 409, 422, 500, 503])
@pytest.mark.parametrize("read", [_spools, _export], ids=["client", "csv_export"])
def test_an_answer_that_breaks_off_is_the_normal_error(read, status, monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)

    def answer(handler):
        handler.send_response(status)
        handler.send_header("Content-Length", "900")
        handler.end_headers()
        handler.wfile.write(b'{"message": "half')

    server = _stub(answer)
    try:
        with pytest.raises(InventoryError) as error:
            read(f"http://127.0.0.1:{server.server_port}")
    finally:
        server.shutdown()
        server.server_close()
    assert error.value.status == (None if status == 200 else status) and error.value.body == {}


def test_only_a_refused_change_has_a_sentence(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)

    def said(method, status, **body):
        def refuse(*_):
            raise InventoryError("raw", status=status, body={"message": "Not now.", **body})

        with pytest.raises(InventoryError) as error:
            CompatibleClient("http://inventory", 2, refuse)._request(method, "spool/1", {})
        return error.value.said

    assert [said("PATCH", s) for s in (400, 405, 409, 422, 503)] == ["Not now."] * 5
    assert [said("PATCH", s) for s in (401, 404, 500, 502)] == [""] * 4
    assert said("PATCH", 503, code=MAINTENANCE_CODE) == "Not now."
    assert said("GET", 422) == said("GET", 503) == ""
    assert said("PATCH", 503, code="other_refusal") == said("PATCH", 422, message="  ") == ""
    detail = [{"loc": ["body"], "msg": "too low", "type": "value_error"}]
    assert said("PATCH", 422, message=None, detail=detail) == "too low"
    assert said("PATCH", 422, message=None, detail=detail * 2) == ""


@pytest.fixture
def real(inventory, monkeypatch):  # noqa: F811
    """(a request to the Hub, the inventory file): the Hub's API and Setup page in front of the real built-in service."""
    monkeypatch.setattr(pairing, "authorize", lambda token, client=None:
                        ("test-phone", None) if token == "synthetic" else None)
    meta = inventory.with_name("inventory-meta.db")
    inventory_meta.create(meta)
    with _listen(native.create_app(inventory, meta=meta)) as service:
        url = str(service.base_url).rstrip("/")
        monkeypatch.setattr(inventory_backends, "NATIVE_URL", url)
        config.save({**native_at(url), "modules": {"server": True, "enterprise": False}})
        with _listen(api.create_app(setup={"hosts": lambda: {"localhost"}, "helper": _check})) as hub:
            def send(method, path, body):
                if path.startswith("/setup/"):
                    return hub.request(method, path, json={**body, "code": "synthetic"},
                                       headers={"Origin": "https://localhost"})
                return hub.request(method, path, json=body, headers=PHONE)

            yield send, inventory


EDITS = {
    "phone_spool": ("PATCH", "/api/spools/1", {"remaining": 280, "dry_run": False}, "message"),
    "setup_spool": ("POST", "/setup/api/spools/1", {"remaining": 280, "dry_run": False}, "error"),
    "phone_vendor": ("PATCH", "/api/vendors/1", {"name": "Gamma"}, "message"),
    "setup_vendor": ("POST", "/setup/api/inventory/vendors/1", {"name": "Gamma"}, "error"),
}  # method, path, body, and the field of the reply that a person reads


@pytest.mark.parametrize("edit", EDITS)
def test_an_edit_during_maintenance_says_so(edit, real):
    send, database = real
    method, path, body, field = EDITS[edit]
    with work_admission.lease(work_admission.inventory_lock(database), exclusive=True):
        refused = send(method, path, body)
    assert refused.status_code == 502 and refused.json()[field].endswith("Inventory maintenance is in progress")
    assert send(method, path, body).status_code == 200


@pytest.mark.parametrize("edit", ["phone_spool", "setup_spool"])
def test_a_refused_weight_says_why(edit, real):
    send, database = real
    with closing(sqlite3.connect(database)) as db, db:      # a stored weight that the service refuses to work with
        db.execute("UPDATE spool SET payload = json_set(payload, '$.initial_weight', -5) WHERE id = 1")
    method, path, body, field = EDITS[edit]
    refused = send(method, path, body)
    assert refused.status_code == 502 and refused.json()[field].endswith("-> 422: invalid initial weight"), refused.text


@pytest.mark.parametrize("body", [{"name": "NFC", "field_type": "float"}, {"name": "X", "field_type": "no_such_type"}],
                         ids=["type_change", "unknown_type"])
def test_a_refused_field_change_is_called_refused(body, real):
    send, _ = real
    path = "/setup/api/inventory/fields/spool/extra_a"
    if body["field_type"] == "float":
        made = send("POST", path, {"name": "NFC", "field_type": "text"})
        assert made.status_code == 200, made.text
    refused = send("POST", path, body)
    print(refused.status_code, refused.text)
    assert refused.status_code == 400 and refused.json()["code"] == "bad_field"
    assert "not reachable" not in refused.text


@pytest.mark.parametrize("status, code, text", [(None, 502, "not reachable"), (422, 400, "did not accept"),
                                                (500, 502, "could not do that"), (503, 502, "could not do that")])
def test_setup_tells_silence_from_a_refusal(status, code, text, app, inv):  # noqa: F811
    inv.error = InventoryError("PATCH vendor/1", status=status, body={"x": MARK})
    reply = post(client(app), "inventory/vendors/1", {"name": "Gamma"})
    assert reply.status_code == code and text in reply.json()["error"] and MARK not in reply.text


SENTENCES = {
    "clean": ("Field type cannot be changed.", True),
    "longest": ("x" * SAID_CHARS, True),
    "too_long": (MARK + "x" * SAID_CHARS, False),
    "two_lines": (f"first\n{MARK}", False),
    "not_text": ({"inner": MARK}, False),
    "empty": ("", False),
}  # the service's `message`, and whether a page may show it


@pytest.mark.parametrize("case", SENTENCES)
def test_only_a_clean_sentence_of_a_refused_change_reaches_a_page(case, app, inv):  # noqa: F811
    message, shown = SENTENCES[case]
    inv.error = InventoryError("POST field/spool/x -> 400", status=400, body={"message": message, "x": MARK})
    reply = post(client(app), "inventory/fields/spool/x", {"name": "X", "field_type": "text"})
    assert reply.status_code == 400 and reply.json()["code"] == "bad_field"
    assert (reply.json()["error"] == message) is shown and MARK not in reply.text and reply.json()["error"]
    with pytest.raises(admin.Refused) as refused:
        admin.set_currency(inv, "usd")
    assert (str(refused.value) == message) is shown and MARK not in str(refused.value) and str(refused.value)
