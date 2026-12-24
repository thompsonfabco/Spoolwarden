"""The text of the inventory service's refusals stays in the Hub: no error text repeats it, the log keeps its
size only, and one clean sentence (`message`) of a refused change is all that reaches a page or a phone."""
import contextlib
import json
import logging
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from fakes.command_hub import command_hub
from fakes.hub_settings import native_at
from spoolwarden import api, config, csv_io, datastore_mode, demo, history_cli, inventory_backends, inventory_meta, locations_cli
from spoolwarden import native_inventory_service as native, pairing, reader_api, storage, storage_api, work_admission
from spoolwarden.api import middleware
from spoolwarden.cli import cmd_inventory
from spoolwarden.setup_console import inventory_tab, texts
from spoolwarden.web import mcp_tools
from spoolwarden.inventory import AddFailed, AddResult, admin
from spoolwarden.inventory_backends import CompatibleClient
from spoolwarden.inventory_client import MAINTENANCE_CODE, SAID_CHARS, InventoryClient, InventoryError, refusal_text
from test_ni6_console import app, client, env, inv, post, rec  # noqa: F401 - the Setup page with a fake inventory
from test_setup_page import CODE, H
from test_spoolman import _stub
from test_storage_atomic import body as rows_of, locations, plan  # noqa: F401
from test_storage_plan_compat import Inventory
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
    if edit.startswith("phone"):     # the phone app gets a plain answer; the setup page shows the service's words
        assert refused.status_code == 503 and refused.json()[field] == (
            "The inventory is being maintained. Try again in a minute."), refused.text
    else:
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


USERS = {
    "plain": (f"http://hub:{SECRET}@192.0.2.7:8000/x said no", "http://192.0.2.7:8000/x said no"),
    "percent": (f"See http://me%40home:{SECRET}%2F%3A@inventory.example.", "See http://inventory.example."),
    "at_and_colon": (f"http://me@home:{SECRET}@a:b@inventory.example/api", "http://inventory.example/api"),
    "slash": (f"postgresql://hub:a/{SECRET}?#@db.example/inv", "postgresql://db.example/inv"),
    "no_password": (f"mqtts://{SECRET}@broker.example failed", "mqtts://broker.example failed"),
    "empty_user": (f"redis://:{SECRET}@cache.example", "redis://cache.example"),
    "several": (f"http://a:{SECRET}@one.example and ftp://b:{SECRET}@two.example", "http://one.example and ftp://two.example"),
    "one_word": (f"http://a:{SECRET}@one.example,http://b:{SECRET}@two.example", "http://one.example,http://two.example"),
    "ipv6": (f"http://hub:{SECRET}@[2001:db8::7]:8000/ is busy", "http://[2001:db8::7]:8000/ is busy"),
    "driver": (f"postgresql+psycopg://hub:{SECRET}@db.example/inv", "postgresql+psycopg://db.example/inv"),
    "quoted": (f"Cannot open 'hub:{SECRET}@db'", "Cannot open 'db'"),
    "mail_like": (f"Cannot open mailto:hub:{SECRET}@db.example", "Cannot open db.example"),
    "no_scheme": (f"Cannot open (hub:{SECRET}@db.example:5432)", "Cannot open (db.example:5432)"),
}  # a sentence with the user and password of an address, and what may be shown of it


def _phone(error, request):
    return json.loads(middleware._to_response(error).body)["message"]


def _connector(error, request):
    return mcp_tools.error_text(error)


def _setup(error, request):
    request.getfixturevalue("inv").error = error
    return post(client(request.getfixturevalue("app")), "inventory/vendors/1", {"name": "Gamma"}).json()["error"]


def _reader(error, request):
    request.getfixturevalue("env")

    async def fail(_):
        raise error

    reader = reader_api.Reader(SimpleNamespace(kit_bridge=lambda: None), None, lan_cidrs=["192.168.1.0/24"])
    reader._seen = lambda *_: None
    reader.tokens.identify = lambda token: "1"
    with TestClient(Starlette(routes=[Route("/x", reader._gated(fail))]), client=("192.168.1.20", 50000)) as hub:
        return hub.get("/x").text


def _command(error, request):
    printed = request.getfixturevalue("capsys")

    def refuse(path):
        raise error

    request.getfixturevalue("monkeypatch").setattr(cmd_inventory, "_client", lambda: SimpleNamespace(delete=refuse))
    assert cmd_inventory.cmd_delete("vendor", 1, True) == 1
    return " ".join(printed.readouterr().err.split())


SURFACES = {"phone": _phone, "setup": _setup, "reader": _reader, "connector": _connector, "command": _command}  # who shows a refusal


def _refused(message, status=422):
    return InventoryError(refusal_text("PATCH", "spool/1", status), status=status, body={"message": message})


@pytest.mark.parametrize("case", USERS)
def test_the_user_and_password_of_an_address_are_taken_out(case):
    sentence, shown = USERS[case]
    assert _refused(sentence).said == shown


@pytest.mark.parametrize("surface", SURFACES)
def test_no_surface_shows_the_password_of_an_address(surface, request, caplog):
    sentence = " ".join(text for text, _ in USERS.values())
    with caplog.at_level(logging.DEBUG):
        seen = SURFACES[surface](_refused(sentence[:SAID_CHARS]), request)
    start = "http://19" if surface == "reader" else "http://192.0.2.7:8000/x said no"     # the reader's display is short
    assert start in seen and SECRET not in seen and "home" not in seen
    assert SECRET not in caplog.text and "said no" not in caplog.text


@pytest.mark.parametrize("text", ["Write to help@example.org.", "http://192.0.2.7:8000/spool/1 said no", "Use 10:30 @ home",
                                  "Write to mailto:help@example.org.", "Ask (MAILTO:help@example.org), then retry",
                                  "Location 'Box:2' is full", "Location 'Box: 2@home' is full"])
def test_a_sentence_without_a_user_in_an_address_stays(text):
    assert _refused(text).said == text


def test_the_action_of_a_mode_refusal_has_no_password():
    sentence, shown = USERS["plain"]
    fields = datastore_mode.refusal_fields(datastore_mode.DatastoreRefused("sealed_source", action=sentence))
    error = InventoryError("x", status=503, body=fields)
    assert datastore_mode.refusal_from(error).action == shown


PAUSED = "Inventory maintenance is in progress"  # what the built-in service says while it refuses changes


@pytest.mark.parametrize("surface", ["phone", "connector", "import"])
def test_an_add_that_stops_part_way_says_why(surface, request, monkeypatch, caplog):
    try:
        raise AddFailed("the add stopped", AddResult(spool_ids=[7])) from _refused(PAUSED, 503)
    except AddFailed as error:
        stopped = error
    assert PAUSED not in str(stopped)
    with caplog.at_level(logging.DEBUG):
        if surface == "import":
            def fail(*_, **__):
                raise stopped

            monkeypatch.setattr(csv_io, "import_spools", fail)
            seen = client(request.getfixturevalue("app")).post("/setup/api/import/spools?dry_run=0", content=b"x\n",
                                                               headers={**H, "X-Setup-Code": CODE}).text
        else:
            seen = SURFACES[surface](stopped, request)
    assert PAUSED in seen and PAUSED not in caplog.text


def test_a_refused_delete_says_why_on_the_command_line(request):
    assert PAUSED in _command(_refused(PAUSED, 503), request)


@pytest.mark.parametrize("count", [2, 21], ids=["answer", "job"])
def test_an_unfinished_rename_says_why(count, locations, monkeypatch, caplog):  # noqa: F811
    sm = Inventory(["Rack"] * count)
    storage.set_rename_plan(plan(count))

    def refuse(path, values):
        raise _refused(PAUSED, 503)

    monkeypatch.setattr(sm, "patch", refuse)
    with caplog.at_level(logging.DEBUG):
        if count == 2:
            with pytest.raises(storage_api.StorageRefused) as refused:
                storage_api.save(sm, rows_of(sm))
            assert PAUSED not in str(refused.value) and PAUSED in locations_cli.reason(refused.value)
            seen = refused.value.shown
        else:
            assert storage_api.save(sm, rows_of(sm))["job"]
            end = time.monotonic() + 20
            while storage_api.job_state()["state"] == "running" and time.monotonic() < end:
                time.sleep(0.02)
            seen = storage_api.job_state()["error"]
    assert PAUSED in seen and "Fix: Save again when that is settled." in seen and "may be down" not in seen
    assert PAUSED not in caplog.text


READS = ("vendors", "fields/spool", "currency")  # what the Setup page reads from the service


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize("status, text", [(400, "could not answer"), (405, "could not answer"), (409, "could not answer"),
                                          (422, "could not answer"), (500, "could not answer"), (502, "not reachable"),
                                          (504, "no answer in time")])
def test_setup_does_not_call_a_refused_read_a_change(status, text, read, app, service, monkeypatch):  # noqa: F811
    url = service(status, json.dumps({"message": MARK}).encode())
    monkeypatch.setattr(inventory_tab, "_client", lambda: InventoryClient(url, timeout=5))
    reply = client(app).get(f"/setup/api/inventory/{read}")
    assert reply.status_code == 502 and text in reply.json()["error"], reply.text
    assert "change" not in reply.text and "still uses" not in reply.text and MARK not in reply.text


@pytest.mark.parametrize("transport", ["own", "contributed"])
def test_setup_says_when_the_hub_itself_stopped_waiting(transport, app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(demo, "is_on", lambda: False)
    free = threading.Event()
    slow = _stub(lambda handler: free.wait(10))
    url = f"http://127.0.0.1:{slow.server_port}"

    def late(*_):
        raise TimeoutError(MARK)

    sm = InventoryClient(url, timeout=0.3) if transport == "own" else CompatibleClient(url, 1, late)
    monkeypatch.setattr(inventory_tab, "_client", lambda: sm)
    try:
        reply = client(app).get("/setup/api/inventory/vendors")
    finally:
        free.set()
        slow.shutdown()
        slow.server_close()
    assert reply.status_code == 502 and "no answer in time" in reply.json()["error"] and MARK not in reply.text


@pytest.mark.parametrize("language", ["en", "de", "ru"])
@pytest.mark.parametrize("status, key", [(502, "unreachable"), (504, "no_answer"), (500, "change_failed"), (422, "change_refused")])
def test_setup_names_the_failure_in_the_hubs_language(status, key, language, app, inv, monkeypatch):  # noqa: F811
    catalogue = json.loads((Path(__file__).parents[2] / f"strings/{language}.json").read_text(encoding="utf-8"))
    monkeypatch.setattr(texts, "_active_catalogue", lambda: catalogue)
    inv.error = InventoryError("PATCH vendor/1", status=status)
    reply = post(client(app), "inventory/vendors/1", {"name": "Gamma"})
    assert reply.json()["error"] == catalogue[f"hub_inventory_{key}"]


@pytest.mark.parametrize("count", [2, 21], ids=["answer", "job"])
def test_a_first_rename_that_is_refused_says_why(count, locations, monkeypatch, capsys, caplog):  # noqa: F811
    sm = Inventory(["Rack"] * count)
    sentence, shown = USERS["plain"]

    def refuse(path, values):
        raise _refused(sentence, 503)

    monkeypatch.setattr(sm, "patch", refuse)
    rows = rows_of(sm)["locations"]
    next(r for r in rows if r["name"] == "Rack")["name"] = "Shelf"
    with caplog.at_level(logging.DEBUG):
        assert locations_cli._save(SimpleNamespace(sm=sm, before=storage.load()), rows, "Saved.") == 1
    printed = " ".join(capsys.readouterr().err.split())
    assert shown in printed and "-> 503" not in printed and "may be down" not in printed and "did not answer" not in printed
    assert ("Fix: Save again when that is settled." in printed) is (count == 21) and "is running" not in printed
    assert SECRET not in printed and "said no" not in caplog.text
    assert locations_cli.reason(_refused(sentence, 503)) == shown       # the settings menu


@pytest.fixture
def built_in(inventory):  # noqa: F811
    """(a client of the real built-in service, a function that puts the service in maintenance for a `with` block)."""
    meta = inventory.with_name("inventory-meta.db")
    inventory_meta.create(meta)
    with _listen(native.create_app(inventory, meta=meta)) as service:
        yield (InventoryClient(str(service.base_url).rstrip("/"), timeout=5),
               lambda: work_admission.lease(work_admission.inventory_lock(inventory), exclusive=True))


# four rows; the second cannot be read and is left out
SPOOLS_CSV = "vendor,name,material,net,count,location\nBeta,PLA,PLA,1000,1,Rack\nBeta,,PLA,1000,1,Rack\n" \
             "Beta,PLA,PLA,1000,3,Rack\nBeta,PLA,PLA,1000,1,Rack\n"


def _imports_into(sm, monkeypatch):
    """The Setup page's imports run as they are, with `sm` in place of the page's own client."""
    spools, places = csv_io.import_spools, csv_io.import_locations
    monkeypatch.setattr(csv_io, "import_spools", lambda _, *args, **kw: spools(sm, *args, **kw))
    monkeypatch.setattr(csv_io, "import_locations", lambda *args, **kw: places(*args, **{**kw, "sm": sm}))


def _import(kind, text, sm, tmp_path, monkeypatch, capsys):
    """(exit code, standard output, standard error as one line) of `spoolwarden import <kind> <file> --yes`."""
    monkeypatch.setattr(history_cli, "_need_root", lambda *_: None)
    (tmp_path / "in.csv").write_text(text, encoding="utf-8")
    with command_hub(sm if sm is not None else object(), tmp_path) as api:     # the Hub adds the spools
        code = history_cli.cmd_import(lambda: sm, kind=kind, file=str(tmp_path / "in.csv"), yes=True, api=api)
    got = capsys.readouterr()
    print(got.err)
    return code, got.out, " ".join(got.err.split())


def test_a_spool_import_refused_at_the_first_write_says_why(built_in, app, tmp_path, monkeypatch, capsys, caplog):  # noqa: F811
    sm, maintenance = built_in
    _imports_into(sm, monkeypatch)
    with maintenance(), caplog.at_level(logging.DEBUG):
        reply = client(app).post("/setup/api/import/spools?dry_run=0", content=SPOOLS_CSV.encode(),
                                 headers={**H, "X-Setup-Code": CODE})
        code, _, printed = _import("spools", SPOOLS_CSV, sm, tmp_path, monkeypatch, capsys)
    assert reply.status_code == 502 and reply.json()["error"].endswith(PAUSED) and reply.json()["partial_spool_ids"] == []
    assert code == 1 and f"Error: {PAUSED}. No spool was added. Fix: run the same command again" in printed
    assert PAUSED not in caplog.text and len(sm.get("spool")) == 1
    assert _import("spools", SPOOLS_CSV, sm, tmp_path, monkeypatch, capsys)[0] == 0 and len(sm.get("spool")) == 6


def test_a_spool_import_that_stops_names_the_rows_it_made(built_in, tmp_path, monkeypatch, capsys):
    sm, maintenance = built_in
    send, sent = sm.post, []

    def post(path, body):
        sent.append(path)
        with maintenance() if sent.count("spool") > 3 else contextlib.nullcontext():
            return send(path, body)

    monkeypatch.setattr(sm, "post", post)
    code, _, printed = _import("spools", SPOOLS_CSV, sm, tmp_path, monkeypatch, capsys)
    assert code == 1 and len(sm.get("spool")) == 4
    assert f"{PAUSED}. Added before the import stopped: row 1 (spools 2), row 3 (2 of 3, spools 3, 4)." in printed
    assert "take the rows that were added out of the file" in printed


def test_an_import_without_an_answer_says_what_may_exist(built_in, tmp_path, monkeypatch, capsys):
    sm, _ = built_in
    gone = InventoryClient("http://127.0.0.1:9", timeout=15)       # Windows needs two seconds to say that a connection is refused
    code, _, printed = _import("spools", SPOOLS_CSV, gone, tmp_path, monkeypatch, capsys)
    assert code == 1 and "No spool was added." in printed and "may have added one" not in printed   # nothing was sent yet
    send, sent = sm.post, []

    def post(path, body):       # the connection for spool number `refused` is refused, so that spool was never sent
        sent.append(path)
        return (gone.post if sent.count("spool") == refused else send)(path, body)

    monkeypatch.setattr(sm, "post", post)
    for refused, said in ((1, "No spool was added."), (3, "Added before the import stopped: row 1 (spools 2), row 3 (1 of 3, spools 3).")):
        sent.clear()
        code, _, printed = _import("spools", SPOOLS_CSV, sm, tmp_path, monkeypatch, capsys)
        assert code == 1 and "The inventory did not answer" in printed and said in printed
        assert "not known" not in printed and "may have added one" not in printed


@pytest.mark.parametrize("cause, redirected, unsent", [
    (ConnectionRefusedError(), False, True), (socket.gaierror(), False, True), (ConnectionRefusedError(), True, False),
    (TimeoutError(), False, False), (ConnectionResetError(), False, False), (BrokenPipeError(), False, False)])
def test_only_a_refused_connection_is_called_never_sent(cause, redirected, unsent, monkeypatch):
    def urlopen(request, timeout):
        if redirected:
            request.redirect_dict = {}
        raise urllib.error.URLError(cause)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(InventoryError) as raised:
        InventoryClient("http://127.0.0.1:9").post("spool", {})
    assert raised.value.unsent is unsent
    with pytest.raises(InventoryError) as raised:       # the same through a contributed transport
        CompatibleClient("http://127.0.0.1:9", 1, InventoryClient("http://127.0.0.1:9")._request).post("spool", {})
    assert raised.value.unsent is unsent


# how the answer to a stored spool gets lost: by the status of a proxy, by a body that is no spool, or with the connection
LOST = {"500": (500, b""), "502": (502, b"<html>"), "504": (504, b"<html>"), "not_json": (200, b"<html>"),
        "empty": (200, b""), "no_id": (200, b"{}"), "cut_off": None}


@pytest.fixture
def lossy(built_in):
    """(a client of the real built-in service through a proxy, the proxy's plan): the proxy hands every request to the
    service. `plan["lose"] = (n, how)` gives the caller `LOST[how]` in place of the service's answer to spool number n."""
    sm, _ = built_in
    plan = {"lose": (0, ""), "spools": 0}

    def answer(handler):
        size = int(handler.headers.get("Content-Length") or 0)
        request = urllib.request.Request(sm.base_url + handler.path, data=handler.rfile.read(size) if size else None,
                                         method=handler.command, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=5) as reply:
                status, body = reply.status, reply.read()
        except urllib.error.HTTPError as refusal:
            status, body = refusal.code, refusal.read()
        if handler.command == "POST" and handler.path.endswith("/spool"):
            plan["spools"] += 1
            if plan["spools"] == plan["lose"][0]:
                assert status in (200, 201)                # the service stored the spool
                if LOST[plan["lose"][1]] is None:
                    handler.close_connection = True
                    return
                status, body = LOST[plan["lose"][1]]
        handler.send_response(status)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    server = _stub(answer)
    handlers = server.RequestHandlerClass
    handlers.do_POST = handlers.do_PATCH = handlers.do_PUT = handlers.do_GET
    yield InventoryClient(f"http://127.0.0.1:{server.server_port}", timeout=5), plan
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("how", LOST)
@pytest.mark.parametrize("number, row, made", [(1, 1, None), (2, 3, "row 1 (spools 2)"),
                                               (3, 3, "row 1 (spools 2), row 3 (1 of 3, spools 3)")])
def test_a_spool_import_whose_answer_is_lost_calls_the_row_unknown(number, row, made, how, lossy, tmp_path, monkeypatch,
                                                                   capsys):
    sm, plan = lossy
    plan["lose"] = (number, how)
    code, _, printed = _import("spools", SPOOLS_CSV, sm, tmp_path, monkeypatch, capsys)
    assert code == 1 and len(sm.get("spool")) == 1 + number         # one more than the import was told of
    assert f"The result of row {row} is not known: a spool of it may have been added. Fix: look at the newest spools first" \
        in printed
    assert "No spool was added" not in printed and "when that is settled" not in printed
    assert (f"Added before the import stopped: {made}. The result" in printed) if made else ("Added before" not in printed)


def test_a_lost_answer_for_the_filament_leaves_no_spool_in_doubt(built_in, tmp_path, monkeypatch, capsys):
    sm, _ = built_in
    send = sm.post

    def post(path, body):
        send(path, body)
        raise InventoryError(refusal_text("POST", path, 504), status=504)

    monkeypatch.setattr(sm, "post", post)
    code, _, printed = _import("spools", SPOOLS_CSV.replace("Beta,PLA", "Beta,PLA new"), sm, tmp_path, monkeypatch, capsys)
    assert code == 1 and len(sm.get("spool")) == 1
    assert "No spool was added. Fix: run the same command again" in printed and "not known" not in printed


@pytest.mark.parametrize("kind", ["spools", "locations"])
def test_an_import_that_the_database_mode_stops_says_what_to_do(kind, tmp_path, monkeypatch, capsys):
    refusal = datastore_mode.DatastoreRefused("sealed_source", action="Finish the move")

    def stop(*_, dry_run, **__):
        if dry_run:
            return {"rows": [], "add": 1}
        if kind == "locations":
            raise refusal
        raise AddFailed("events refused", AddResult(spool_ids=[7])) from refusal

    monkeypatch.setattr(csv_io, f"import_{kind}", stop)
    code, _, printed = _import(kind, SPOOLS_CSV, None, tmp_path, monkeypatch, capsys)
    assert code == 1 and "(sealed_source)" in printed and "Fix: Finish the move. " in printed
    assert ("row 1 (spools 7)" if kind == "spools" else "No location was changed.") in printed


def test_a_location_import_that_is_refused_says_why(built_in, locations, app, tmp_path, monkeypatch, capsys, caplog):  # noqa: F811
    sm, maintenance = built_in
    sm.patch("spool/1", {"location": "Box 01"})
    rename = "name,type,count,prefix,fill\nBox,containers,3,Case ,any\n"
    _imports_into(sm, monkeypatch)
    before = storage._file().read_bytes()
    with maintenance(), caplog.at_level(logging.DEBUG):
        reply = client(app).post("/setup/api/import/locations?dry_run=0", content=rename.encode(),
                                 headers={**H, "X-Setup-Code": CODE})
        assert reply.status_code == 502 and reply.json()["error"] == PAUSED
        storage._file().write_bytes(before)                     # as if the page had not begun the rename
        code, _, printed = _import("locations", rename, sm, tmp_path, monkeypatch, capsys)
    assert code == 1 and f"Error: {PAUSED}. A rename of storage locations is not finished. Fix: Save the storage" in printed
    assert "-> 503" not in printed and PAUSED not in caplog.text
