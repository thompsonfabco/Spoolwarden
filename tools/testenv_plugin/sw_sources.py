"""The two filled source Hubs for conversion (reports/w01-db-test-plan.md, "Needed before testing", point 2).

`split_enterprise` is a Hub that ran with Enterprise from the start: its inventory and its side stores are files,
its users and policy are in PostgreSQL. `home_turned_enterprise` is a Hub filled as a Home Hub that turned
Enterprise on afterwards. Both are made by the product's own functions, from the T01 goldens' seed (the compatible
API contract's inventory), so nothing is hand-written into a store. A test file that uses them must be named in
datastore_harness/legacy_split_files.txt: the harness then gives it the LEGACY_SPLIT record."""
from __future__ import annotations

import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import pytest

_PASSWORD = "Qv7#Tide-Lamp-9183"                 # every made user's password
_LOOKUP = "93.184.216.34"                        # the stubbed address of the webhook target; nothing connects
ROLES = ("administrator", "operator", "viewer")  # one user of each


@dataclass(frozen=True)
class Source:
    """What a conversion case reads."""

    root: Path                                   # FK_ETC, FK_STATE and FK_OPT are its etc/, state/ and opt/
    inventory: Path                              # the folder of inventory.db and inventory-meta.db
    url: str                                     # the running Hub-local inventory service
    authority: str                               # the inventory authority the side stores are filed under
    users: tuple[str, ...]                       # ids of the made users (empty before Enterprise)


def _folders(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from spoolwarden import pairing

    for name in ("etc", "state", "opt"):
        (root / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(root / name))
    pairing.make_cert("fkhost", [], root / "etc")


def _side_stores(url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """One record in the file stores a conversion moves; returns the inventory authority."""
    from spoolwarden import config, event_sink, shopping_list, storage, usage_cost, webhooks
    from spoolwarden.inventory import advice, recalls
    from spoolwarden.inventory_client import InventoryClient
    from spoolwarden.inventory_identity import authority_id
    from spoolwarden.setup_console import inventory_advice_tab

    config.save({**config.load(), "inventory_backend": "native", "spoolman_url": url, "placement": {"box_count": 2}})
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
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (_LOOKUP, port))])
    webhooks.configure({"url": "https://hooks.example.test/delivery", "kinds": ["backup.finished"]})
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
    import test_spoolman_api_compat as compat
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
    compat._seed(path, meta)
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
