"""AT03-4: the same records, asked of the service on SQLite and on PostgreSQL, give the same JSON, CSV text and
WebSocket events. No recorded Home contract fixture is in the tree, so the SQLite replay is the reference."""
from __future__ import annotations

import csv
import io

from starlette.testclient import TestClient

from spoolwarden import native_inventory_service as nis
from spoolwarden.inventory_database import NativeInventory
from test_w01_t03_1 import _without_times
from test_w01_t03_4 import _fill, both, pg  # noqa: F401

# lists with sort and filter edges, an archived spool and sparse ids
QUERIES = (
    "spool", "spool?allow_archived=true&sort=location:asc", "spool?allow_archived=true&sort=location:desc",
    "spool?allow_archived=true&sort=filament.name:asc,remaining_weight:desc",
    "spool?allow_archived=true&sort=filament.vendor.name:desc", "spool?location=SHELF&allow_archived=true&sort=id:desc",
    "spool?filament.id=1,3&allow_archived=true&sort=comment:asc", "spool?filament.name=a_1",
    "spool?filament.vendor.name=alp&allow_archived=true", "spool?lot_nr=7&allow_archived=true", "spool/3",
    "filament?sort=name:desc", "filament?vendor.id=2", "vendor?sort=name&limit=2&offset=1", "field/spool",
)
TIME_COLUMNS = ("registered", "first_used", "last_used")     # CSV columns that carry the clock
# writes whose events a listener receives; the last one marks the end of the stream
WRITES = (
    ("post", "spool", {"filament_id": 1, "location": "new", "extra": {"nfc_id": "\"04DDEEFF\""}}),
    ("put", "spool/1/use", {"use_weight": 12.5}),
    ("patch", "spool/3", {"archived": True}),
    ("patch", "spool/4", {"location": "Shelf A"}),
    ("post", "spool", {"filament_id": 2, "location": "end-of-stream"}),
)


def _csv_rows(text: str) -> list[dict]:
    return [{k: v for k, v in row.items() if k not in TIME_COLUMNS} for row in csv.DictReader(io.StringIO(text))]


def _answers(provider, database, base):
    with provider.open() as repo:
        _fill(NativeInventory(repo, compat=True))
    lists, exports, events = [], [], []
    with TestClient(nis.create_app(database, provider=provider), base_url="http://localhost") as client:
        for query in QUERIES:
            answer = client.get(base + query)
            assert answer.status_code == 200, (query, answer.text)
            lists.append((query, _without_times(answer.json()), answer.headers.get("x-total-count")))
        for kind in ("spools", "filaments"):
            answer = client.get(base + f"export/{kind}?fmt=csv")
            assert answer.status_code == 200, answer.text
            exports.append((answer.text.splitlines()[0], _csv_rows(answer.text)))
        with client.websocket_connect(f"ws://localhost{base}spool") as socket:
            for method, path, body in WRITES:
                answer = client.request(method.upper(), base + path, json=body)
                assert answer.status_code < 300, (path, answer.text)
            while True:
                message = socket.receive_json()
                message.pop("date")
                events.append(_without_times(message))
                if message["payload"].get("location") == "end-of-stream":
                    break
    return lists, exports, events


def test_json_csv_and_events_are_equal_on_both_stores(both, tmp_path, inventory_api):
    lite, postgres = both
    database = tmp_path / "inventory.db"
    expected = _answers(lite, database, inventory_api)
    found = _answers(postgres, database, inventory_api)
    for name, want, got in zip(("lists", "csv", "events"), expected, found):
        assert got == want, name
    assert len(expected[2]) >= len(WRITES)
