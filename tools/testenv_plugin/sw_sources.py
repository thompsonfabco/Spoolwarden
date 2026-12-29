"""The two filled source Hubs for conversion (reports/w01-db-test-plan.md, "Needed before testing", point 2).

`split_enterprise` is a Hub that ran with Enterprise from the start: its inventory and its side stores are files,
its users and policy are in PostgreSQL. `home_turned_enterprise` is a Hub filled as a Home Hub that turned
Enterprise on afterwards. Both are made by the product's own functions, from the T01 goldens' seed (the compatible
API contract's inventory), so nothing is hand-written into a store. A test file that uses them must be named in
datastore_harness/legacy_split_files.txt: the harness then gives it the LEGACY_SPLIT record."""
from __future__ import annotations

import json
import socket
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import pytest

_PASSWORD = "Qv7#Tide-Lamp-9183"                 # every made user's password
_LOOKUP = "93.184.216.34"                        # the stubbed address of the webhook target; nothing connects
_HOOK_HOST = "hooks.example.test"                # the webhook target's host, the only name the stub resolves
ROLES = ("administrator", "operator", "viewer")  # one user of each


@dataclass(frozen=True)
class Source:
    """What a conversion case reads."""

    root: Path                                   # its etc/, state/ and opt/ are the Hub's folders
    inventory: Path                              # the folder of inventory.db and inventory-meta.db
    url: str                                     # the running Hub-local inventory service
    authority: str                               # the inventory authority the side stores are filed under
    users: tuple[str, ...]                       # ids of the made users (empty before Enterprise)


def _folders(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from spoolwarden import config, pairing

    database = config.paths().etc / "enterprise" / "database.xml"     # written by the PostgreSQL fixture
    wiring = database.read_bytes()
    for name in ("etc", "state", "opt", "backups"):
        (root / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(root / name))
    (root / "etc" / "enterprise").mkdir(exist_ok=True)
    (root / "etc" / "enterprise" / "database.xml").write_bytes(wiring)
    pairing.make_cert("swhost", [], root / "etc")


def _seed(path: Path, meta: Path) -> None:
    """The compatible API contract's inventory in a new native store."""
    from spoolwarden import inventory_meta
    from spoolwarden.inventory_database import import_inventory

    data = Path(__file__).resolve().parents[2] / "server" / "tests" / "data" / "compat_api_v027_contract.json"
    seed = json.loads(data.read_text(encoding="utf-8"))["seed"]
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=seed["vendors"], filaments=seed["filaments"],
                         spools=[{k: v for k, v in row.items() if k not in ("remaining_length", "used_length")}
                                 for row in seed["spools"]])
    inventory_meta.create(meta)
    with closing(inventory_meta.open_meta(meta, write=True)) as db:
        inventory_meta.import_fields(db, [field for rows in seed["fields"].values() for field in rows])
        inventory_meta.set_currency(db, json.loads(seed["currency"]["value"]))


def _side_stores(url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """One record in the file stores a conversion moves; returns the inventory authority."""
    from spoolwarden import config, event_sink, inventory_api_clients, inventory_migration, pairing, shopping_list
    from spoolwarden import storage, usage_cost, webhooks
    from spoolwarden.inventory import advice, recalls
    from spoolwarden.inventory_client import InventoryClient
    from spoolwarden.inventory_identity import authority_id
    from spoolwarden.setup_console import inventory_advice_tab

    config.save({**config.load(), "inventory_backend": "native", "inventory_url": url,
                 "placement": {"box_count": 2}})     # save writes the older address key with it
    InventoryClient(url).ensure_fields()
    cfg = config.load()
    authority = authority_id(cfg)
    product = {"id": 1, "name": "PLA", "material": "PLA", "vendor": {"id": 1, "name": "Acme"}}
    shopping_list.save(authority, product, {"unit": "spools", "target": 2, "revision": 0})
    usage_cost.inventory_currency(authority, "EUR")
    recalls.update(authority, {1: product}, {"revision": 0, "filament_id": 1, "date": "2026-01-02",
                                             "scope": "product", "source": "maker"})
    advice.revise(authority, {1: product}, {"name": "spare", "revision": 0, "remove": True})
    layout = storage.migrate(cfg)
    storage.save(layout, before=layout)
    sample = {"authority": authority, "spool_id": 3, "line": "Standard", "construction": "cardboard", "revision": "A"}
    inventory_advice_tab.perform("weigh_empty", {**sample, "confirmed_empty": True, "measured_g": 170,
                                                 "uncertainty_g": 1}, cfg)
    inventory_advice_tab.perform("rate", {"authority": authority, "filament_id": 1, "entry": "first", "adhesion": 4,
                                          "stringing": 3, "dimensions": 5, "quality": 4, "nozzle_mm": 0.4,
                                          "printer": "A", "preset": "Basic r2", "conditions": "dry"}, cfg)
    inventory_api_clients.save(inventory_api_clients.ClientList(None, (
        inventory_api_clients.Client("192.168.1.40", "Label tool", "read-write"),)))
    inventory_migration.queue_follow("printer-a", "add")
    pairing.redeem_code(pairing.issue("source-phone").code)     # one paired device
    real = socket.getaddrinfo

    def lookup(host, port, *args, **kw):
        """Only the webhook's own host is stubbed: every other name, the inventory service's 127.0.0.1 among them,
        resolves as it does, so the Hub's later calls reach it."""
        if host == _HOOK_HOST:
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (_LOOKUP, port))]
        return real(host, port, *args, **kw)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    webhooks.configure({"url": f"https://{_HOOK_HOST}/delivery", "kinds": ["backup.finished"]})
    event_sink.set_sink(event_sink.StoreSink())
    try:
        event_sink.emit("backup.finished", {"type": "hub", "name": "workshop"}, {"file": "source-backup.tar"})
    finally:
        event_sink.set_sink(None)
    return authority


def _enterprise_on() -> tuple[str, ...]:
    """Turn the module on and make one user of each role; returns their ids."""
    from spoolwarden import config
    from spoolwarden.enterprise import users

    cfg = config.load()
    cfg["modules"] = {**(cfg.get("modules") or {}), "enterprise": True}
    config.save(cfg)
    made = [users.create_user(f"source-{role}", role, password=_PASSWORD) for role in ROLES]
    return tuple(str(u["id"] if isinstance(u, dict) else u.id) for u in made)


def _source(request: pytest.FixtureRequest, enterprise_first: bool) -> Iterator[Source]:
    from conftest import _serve
    import enterprise_seal
    from spoolwarden import helper as setup_helper, inventory_backends
    from spoolwarden.enterprise.auth import helper_client
    from spoolwarden.native_inventory_service import create_app

    monkeypatch = request.getfixturevalue("monkeypatch")
    root = request.getfixturevalue("tmp_path")
    request.getfixturevalue("pg_store")
    _folders(root, monkeypatch)
    enterprise_seal.fast_scrypt(monkeypatch)
    inventory = root / "inventory"
    inventory.mkdir()
    path, meta = inventory / "inventory.db", inventory / "inventory-meta.db"
    _seed(path, meta)
    serving = _serve(create_app(path, meta=meta))
    url = next(serving)
    monkeypatch.setattr(inventory_backends, "NATIVE_URL", url)
    helper_client.set_transport(setup_helper.handle)
    try:
        if enterprise_first:
            users = _enterprise_on()
            authority = _side_stores(url, monkeypatch)
        else:
            authority = _side_stores(url, monkeypatch)
            users = _enterprise_on()
        yield Source(root, inventory, url, authority, users)
    finally:
        helper_client.set_transport(None)
        next(serving, None)


@pytest.fixture
def split_enterprise(request: pytest.FixtureRequest) -> Iterator[Source]:
    yield from _source(request, True)


@pytest.fixture
def home_turned_enterprise(request: pytest.FixtureRequest) -> Iterator[Source]:
    yield from _source(request, False)
