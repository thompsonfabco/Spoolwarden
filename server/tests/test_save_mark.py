"""The mark a save leaves inside a spool's record: made with the spool, kept by every change and shown to no client."""
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from spoolwarden import inventory_database as database
from spoolwarden import save_identity
from spoolwarden.inventory_client import InventoryClient, InventoryError
from spoolwarden.inventory_port import inventory_provider
from spoolwarden.native_inventory_service import create_app

SAVE, OTHER, DIGEST = "a" * 64, "b" * 64, "c" * 64  # two saves' keys and the digest of a request
BODY = {"filament_id": 1, "initial_weight": 1000, "spool_weight": 200, "remaining_weight": 900, "location": "Shelf"}  # a new spool
SAVE_ID = "8efe3008-fde2-4e3b-b9a0-e8e7305f35db"  # one client's save


class Local(InventoryClient):
    """The real client's methods over a service in this process."""

    def __init__(self, service):
        super().__init__("http://localhost")
        self.service = service  # the test client of the service

    def _request(self, method, path, body=None):
        reply = self.service.request(method, "/api/v1/" + path, json=body)
        if reply.status_code >= 400:
            raise InventoryError(reply.text, status=reply.status_code, body=reply.json())
        return reply.json()


@pytest.fixture
def path(tmp_path):
    db = tmp_path / "native.db"
    with closing(sqlite3.connect(db)) as conn:
        database.import_inventory(conn, vendors=[], filaments=[{"id": 1, "name": "Synthetic", "material": "PLA", "density": 1.24,
                                                                "diameter": 1.75, "weight": 1000}], spools=[])
    return db


@pytest.fixture
def client(path):
    with TestClient(create_app(path), base_url="http://localhost") as service:
        yield Local(service)


def _save(client, number=0, save=SAVE, digest=DIGEST, **body):
    return inventory_provider(client).save_spool_once({**BODY, **body}, save=save, number=number, digest=digest)


def _marks(path):
    with closing(sqlite3.connect(path)) as conn:
        return [json.loads(raw).get(database.SAVE_MARK) for raw, in conn.execute("SELECT payload FROM spool ORDER BY id")]


def test_the_same_number_is_made_once_and_comes_back_as_it_is_now(client):
    first = _save(client)
    assert "replayed" not in first
    client.patch(f"spool/{first['id']}", {"location": "Drawer", "remaining_weight": 500, "archived": True})
    again = _save(client)
    assert again["replayed"] is True and (again["id"], again["location"], again["remaining_weight"]) == (first["id"], "Drawer", 500)
    assert _save(client, 1)["id"] != first["id"] and _save(client, save=OTHER)["id"] != first["id"]
    assert len(client.get("spool?allow_archived=true")) == 3


def test_another_request_under_the_same_save_is_refused(client):
    _save(client)
    with pytest.raises(InventoryError) as refused:
        _save(client, digest="d" * 64)
    assert refused.value.status == 409 and len(client.get("spool")) == 1


def test_the_spools_of_a_save_are_listed_in_their_order_with_their_identity(client):
    second, first = _save(client, 1), _save(client, 0)
    client.patch(f"spool/{first['id']}", {"archived": True})
    _save(client, save=OTHER)
    assert inventory_provider(client).saved_spools(SAVE) == [
        {"number": 0, "id": first["id"], "registered": first["registered"], "digest": DIGEST},
        {"number": 1, "id": second["id"], "registered": second["registered"], "digest": DIGEST}]
    assert inventory_provider(client).saved_spools("e" * 64) == []


def test_a_mark_survives_every_change_and_no_client_sees_or_sets_one(client, path):
    made = _save(client)
    plain = client.post("spool", {**BODY, database.SAVE_MARK: {"save": SAVE, "number": 5, "digest": DIGEST}})
    client.patch(f"spool/{made['id']}", {"comment": "x", database.SAVE_MARK: None})
    client.use(made["id"], 10)
    assert _marks(path) == [{"save": SAVE, "number": 0, "digest": DIGEST}, None]
    for row in (made, plain, client.get(f"spool/{made['id']}"), *client.get("spool")):
        assert database.SAVE_MARK not in row


@pytest.mark.parametrize("change", [{"save": "x"}, {"digest": ""}, {"number": -1}, {"number": True}, {"spool": None}, {"save": None}])
def test_a_wrong_mark_writes_nothing(client, change):
    with pytest.raises(InventoryError) as refused:
        client.post("spool/save", {"spool": BODY, "save": SAVE, "number": 0, "digest": DIGEST, **change})
    assert 400 <= refused.value.status < 500 and client.get("spool") == []


def test_the_service_says_that_it_can_mark_spools(client, path):
    assert client.get("info?save_replay_v1=true") == {"save_replay_v1": True}
    assert "save_replay_v1" not in client.get("info")
    with TestClient(create_app(path, moonraker_only=True), base_url="http://localhost") as printers:
        assert "save_replay_v1" not in printers.get("/api/v1/info?save_replay_v1=true").text
        assert printers.post("/api/v1/spool/save", json={"spool": BODY, "save": SAVE, "number": 0, "digest": DIGEST}).status_code >= 400
    assert client.get("spool") == []


def _request(**state):
    return SimpleNamespace(state=SimpleNamespace(**state))


def test_a_save_belongs_to_the_caller_the_hub_knows():
    station = _request(paired_device_id="d1", paired_device_scope="station")
    phone = _request(paired_device_id="d1", paired_device_scope="phone")
    assert save_identity.station_scope(station) == "station:d1" and save_identity.station_scope(phone) is None
    assert save_identity.save_scope(phone) == "device:d1"
    assert save_identity.save_scope(_request(rbac_caller={"type": "user", "id": "u1"})) == "user:u1"
    with pytest.raises(ValueError):
        save_identity.save_scope(_request())


def test_an_id_has_one_spelling():
    assert save_identity.save_id(SAVE_ID.upper()) == save_identity.save_id("{" + SAVE_ID + "}") == SAVE_ID
    for wrong in ("", "x", None, 7, SAVE_ID[:-1]):
        with pytest.raises(ValueError):
            save_identity.save_id(wrong)
    assert save_identity.hub_save()[0] == save_identity.HUB_SCOPE and save_identity.hub_save() != save_identity.hub_save()
