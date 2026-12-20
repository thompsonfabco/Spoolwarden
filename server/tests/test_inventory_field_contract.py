"""The custom field contract over the real inventory service: a body with `field_type` only adds, a body without it only
changes the parts it names, and the answer says whether the save is stored, refused or not known (RTA-X0348)."""
from __future__ import annotations

import threading
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from starlette.testclient import TestClient

from spoolwarden import api, inventory_meta, native_inventory_service, pairing
from spoolwarden.inventory_client import InventoryClient, InventoryError
from spoolwarden.inventory_database import create_empty
from spoolwarden.setup_console import inventory_tab
from fakes import serving
from fakes.workshop_hub import hub_app  # noqa: F401 - the Setup application
from test_setup_page import CODE

ORIGIN = "https://127.0.0.1"      # the address Setup accepts requests from


class Editor:
    """One editor of the spool fields through the Hub API or through Setup; `code` reads a refusal's code."""

    def __init__(self, app, setup: bool):
        self.setup, self.client = setup, TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 50000))
        self.path = ("/setup" if setup else "") + "/api/inventory/fields/spool"
        self.headers = {"Origin": ORIGIN, "X-Setup-Code": CODE} if setup else {
            "Authorization": "Bearer " + pairing.redeem_code(pairing.issue().code)}

    def save(self, key, body):
        return self.client.post(f"{self.path}/{key}", headers=self.headers, json={**body, **({"code": CODE} if self.setup else {})})

    def rows(self, reply=None):
        got = (reply or self.client.get(self.path, headers=self.headers).raise_for_status()).json()
        return {f["key"]: f for f in (got["fields"] if self.setup else got)}

    def code(self, reply):
        return reply.json().get("code" if self.setup else "error")


@pytest.fixture
def service(tmp_path):
    """The inventory service on its own empty files."""
    create_empty(tmp_path / "inventory.db")
    inventory_meta.create(tmp_path / "inventory-meta.db")
    running = serving.start(native_inventory_service.create_app(tmp_path / "inventory.db"))
    yield running
    running.stop()


def _editor(way, url, hub_app, monkeypatch):  # noqa: F811
    if way == "setup":
        monkeypatch.setattr(inventory_tab, "_client", lambda: InventoryClient(url))
        return Editor(hub_app[0], True)
    return Editor(api.create_app(sm=InventoryClient(url)), False)


@pytest.fixture(params=["setup", "app"])
def editor(request, service, hub_app, monkeypatch):  # noqa: F811
    return _editor(request.param, service.url, hub_app, monkeypatch)


FIRST = {"name": "Batch", "order": 1, "field_type": "choice", "choices": ["Red", "Blue"]}      # the field added first


@pytest.mark.parametrize("second, status, code", [
    ({"name": "Lot", "order": 3, "field_type": "choice", "choices": ["Red", "Blue"]}, 409, "field_exists"),
    ({"name": "Batch", "order": 1, "field_type": "choice", "choices": ["Green", "Gold"]}, 409, "field_exists"),
    (FIRST, 409, "field_exists"),
    ({"name": "Lot", "order": 1, "field_type": "text"}, 400, "bad_field"),
], ids=["name", "choices", "same", "type"])
def test_an_add_never_changes_a_stored_field(editor, second, status, code):
    stored = editor.rows(editor.save("batch", FIRST))
    reply = editor.save("batch", second)
    assert (reply.status_code, editor.code(reply)) == (status, code), reply.text
    assert editor.rows() == stored and stored["batch"]["choices"] == ["Red", "Blue"]


def test_the_same_key_of_another_entity_is_another_field(editor):
    editor.save("batch", FIRST)
    editor.path = editor.path.replace("spool", "filament")
    assert editor.rows(editor.save("batch", {"name": "Lot", "field_type": "text"}))["batch"]["name"] == "Lot"


def test_two_adds_at_the_same_moment_store_one(service):
    """The check is part of the write: exactly one of the adds is accepted, and its definition is the stored one."""
    start = threading.Barrier(8)

    def add(n):
        start.wait()
        try:
            InventoryClient(service.url).post("field/spool/batch", {"name": f"Batch {n}", "field_type": "text"})
            return f"Batch {n}"
        except InventoryError as e:
            return e.status
    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(add, range(8)))
    stored = {f["key"]: f["name"] for f in InventoryClient(service.url).get("field/spool")}
    assert sorted(x for x in got if isinstance(x, int)) == [409] * 7 and stored["batch"] in got


@pytest.mark.parametrize("when", [0, 1, 2], ids=["before", "between", "after"])
@pytest.mark.parametrize("renamed", ["a", "b", "c"])
def test_a_move_keeps_a_rename_made_meanwhile(editor, when, renamed):
    for n, key in enumerate("abc", 1):
        editor.save(key, {"name": f"Field {key}", "order": n, "field_type": "text"})
    steps = [("b", {"order": 1}), ("a", {"order": 2})]      # the mover's list was read before the rename
    steps.insert(when, (renamed, {"name": "Edited"}))
    for key, body in steps:
        assert editor.save(key, body).status_code == 200, (key, body)
    rows = editor.rows()
    assert [rows[k]["order"] for k in "bac"] == [1, 2, 3]
    assert {k: rows[k]["name"] for k in "abc"} == {k: "Edited" if k == renamed else f"Field {k}" for k in "abc"}


def test_a_change_keeps_every_part_it_does_not_name(editor):
    editor.save("batch", {**FIRST, "unit": "g", "default_value": "Red", "multi_choice": True})
    before = editor.rows()["batch"]
    assert editor.rows(editor.save("batch", {"order": 9}))["batch"] == {**before, "order": 9}
    assert editor.rows(editor.save("batch", {"name": "Lot"}))["batch"] == {**before, "order": 9, "name": "Lot"}


@pytest.mark.parametrize("key", ["3d_note", "_mark", "7", "a" * 64])
def test_a_stored_key_of_an_import_can_be_changed(editor, key, tmp_path):
    """An import stores keys that a new field may not have; renaming and moving them works, adding one does not."""
    with closing(inventory_meta.open_meta(tmp_path / "inventory-meta.db", write=True)) as db:
        inventory_meta.import_fields(db, [{"entity_type": "spool", "key": key, "name": "Old", "field_type": "text", "order": 4}])
    before = editor.rows()[key]
    assert editor.rows(editor.save(key, {"name": "New"}))[key] == {**before, "name": "New"}
    assert editor.rows(editor.save(key, {"order": 2}))[key] == {**before, "name": "New", "order": 2}


@pytest.mark.parametrize("key", ["3d_note", "_mark"])
@pytest.mark.parametrize("body", [{"name": "Note", "field_type": "text"}, {"name": "Note"}], ids=["add", "change"])
def test_a_new_key_starts_with_a_letter(editor, key, body):
    before = editor.rows()
    reply = editor.save(key, body)
    assert (reply.status_code, editor.code(reply)) == (400, "bad_field"), reply.text
    assert editor.rows() == before


@pytest.mark.parametrize("body, code", [
    ({"name": "Lot"}, "bad_field"), ({"order": 1}, "bad_field"), ({}, "bad_field"),
    ({"name": " "}, "bad_field"), ({"field_type": "text"}, "bad_field"), ({"name": "Lot", "field_type": "colour"}, "bad_field"),
    ({"name": "Lot", "field_type": "text", "order": "1"}, "bad_field"),
])
def test_a_refused_body_is_400_and_stores_nothing(editor, body, code):
    before = editor.rows()
    reply = editor.save("batch", body)
    assert (reply.status_code, editor.code(reply)) == (400, code), reply.text
    assert editor.rows() == before


def test_a_saved_field_whose_list_cannot_be_read_is_reported_as_saved(editor, monkeypatch, tmp_path):
    real = InventoryClient._request

    def no_list(self, method, path, body=None):
        if method == "GET":
            raise InventoryError("no answer")
        return real(self, method, path, body)
    with monkeypatch.context() as m:
        m.setattr(InventoryClient, "_request", no_list)
        reply = editor.save("batch", FIRST)
    assert reply.status_code == 200, reply.text
    told = reply.json()
    if editor.setup:
        assert told["fields"] is None
        told = told["saved"]
    with closing(inventory_meta.open_meta(tmp_path / "inventory-meta.db")) as db:
        assert told == next(f for f in inventory_meta.list_fields(db, "spool") if f["key"] == "batch")


class _Silent(BaseHTTPRequestHandler):
    """An inventory service that takes a save and gives no usable answer to it."""
    taken: list[str] = []      # the bodies of the saves it took
    how = "closed"             # `closed`: the connection ends without an answer; `text`: a 200 that is not JSON

    def do_POST(self):  # noqa: N802 - the name the base class calls
        self.taken.append(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if self.how == "text":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<html>")

    def log_message(self, *args):
        pass


@pytest.mark.parametrize("way", ["setup", "app"])
@pytest.mark.parametrize("how", ["closed", "text"])
def test_a_save_without_an_answer_is_reported_as_not_known(way, how, hub_app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(_Silent, "how", how)
    monkeypatch.setattr(_Silent, "taken", [])
    server = HTTPServer(("127.0.0.1", 0), _Silent)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        editor = _editor(way, f"http://127.0.0.1:{server.server_port}", hub_app, monkeypatch)
        reply = editor.save("batch", FIRST)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    assert (reply.status_code, editor.code(reply)) == (503, "save_uncertain"), reply.text
    assert len(_Silent.taken) == 1      # the Hub does not send it again


@pytest.mark.parametrize("way", ["setup", "app"])
def test_a_save_that_never_reached_the_inventory_is_not_called_uncertain(way, service, hub_app, monkeypatch):  # noqa: F811
    editor = _editor(way, service.url, hub_app, monkeypatch)
    service.stop()
    reply = editor.save("batch", FIRST)
    assert reply.status_code == (502 if way == "setup" else 503) and editor.code(reply) != "save_uncertain", reply.text


def test_other_programs_still_add_or_edit_in_one_request(tmp_path):
    """The store's own function, which the port for other programs calls, keeps add-or-edit; only the Hub's port refuses."""
    path = tmp_path / "inventory-meta.db"
    inventory_meta.create(path)
    with closing(inventory_meta.open_meta(path, write=True)) as db:
        inventory_meta.set_field(db, "spool", "batch", {"name": "Batch", "field_type": "text"})
        assert inventory_meta.set_field(db, "spool", "batch", {"name": "Lot", "field_type": "text"})["name"] == "Lot"
        with pytest.raises(inventory_meta.FieldExists):
            inventory_meta.set_field(db, "spool", "batch", {"name": "Third", "field_type": "text"}, typed_adds=True)
        assert next(f for f in inventory_meta.list_fields(db, "spool") if f["key"] == "batch")["name"] == "Lot"
