"""T06-8, D708 B: an undo's credit whose result is unknown stays blocked after a conversion, and the event of a
confirmed deduction that was not yet out is sent once after it.

The states are made on the filled source Hub by its own undo, through the real page and phone routes; the files are
then imported and the Hub runs on PostgreSQL with the native service."""
from __future__ import annotations

import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest

from spoolwarden import config, event_sink, inventory_backends, modules, native_inventory_service as nis, pairing
from spoolwarden import setup_code
from spoolwarden.api import create_app
from spoolwarden.bridge import settlement, usage, usage_ledger
from spoolwarden.enterprise.store import activation
from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.enterprise.store import import_registry
from spoolwarden.enterprise.store.inventory_repo.provider import PostgresStoreProvider
from spoolwarden.enterprise.store.repos import intake_state_c
from spoolwarden.import_adapters import core
from spoolwarden.inventory import import_look
from spoolwarden.inventory_client import UNRECONCILED_CREDIT, InventoryError
from spoolwarden.inventory_identity import observation
from spoolwarden.inventory_port import inventory_provider
from test_setup_page import CODE, HOSTNAME, FakeManager, Helper, client, post
from test_w01_t03_5 import as_hub  # noqa: F401
from test_w01_t06_5b import RUN, SERIAL, _every_compared_store, connection  # noqa: F401
from test_w01_t06_8_usage import FIXTURES, _plan, _row

GRAMS = 12.5        # what every entry of these tests took off its spool
pytestmark = [pytest.mark.skipif(      # every test here runs the converted Hub
    sys.platform == "win32", reason="a conversion runs on Linux only: Windows keeps no database mode record"),
    pytest.mark.usefixtures("as_hub")]  # as root, too, the test's writes take the Hub's database role


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Hub:
    """The filled source Hub, its page and phone routes, and its conversion."""

    def __init__(self, request, fixture: str):
        self.request = request
        self.monkeypatch = request.getfixturevalue("monkeypatch")
        self.source = request.getfixturevalue(fixture)
        _every_compared_store(self.source)
        self.monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
        self.monkeypatch.setenv("SPOOLWARDEN_SETUP_RUN", str(self.source.root / "run"))
        cfg = config.load()
        cfg["modules"] = {**cfg["modules"], "enterprise": False, "printers": True}  # Enterprise off from here on
        cfg["web"] = {**cfg["web"], "lan": ["192.0.2.0/24"]}
        config.save(cfg)
        setup_code.write(CODE)
        event_sink.set_sink(event_sink.StoreSink())
        request.addfinalizer(lambda: event_sink.set_sink(None))
        self.sm = inventory_backends.configured_client(config.load())
        self.token = pairing.redeem_code(pairing.issue("phone").code)     # the paired phone's token
        self.routes()

    def routes(self) -> None:
        """The Hub's app as it runs now: the setup page (unlocked by its code) and the paired phone's API."""
        app = create_app(self.sm, printers=FakeManager(), camera_hub=object(), mapper=object(),
                         enabled_modules=modules.enabled(config.load()),
                         setup={"helper": Helper(), "hosts": lambda: {HOSTNAME}, "client_factory": None})
        self.page, self.phone = client(app), client(app)
        self.phone.headers["Authorization"] = "Bearer " + self.token

    def tap(self, route: str, entry: str) -> tuple[int, str]:
        """The undo of `entry` on one route: the status, and the refusal's words."""
        r = (post(self.page, f"usage/{entry}/undo") if route == "page"
             else self.phone.post(f"/api/usage/{entry}/undo", json={}))
        return r.status_code, "" if r.status_code == 200 else r.text

    def entry(self) -> dict:
        """An entry of spool 1 as the Hub's settlement logs it."""
        seen = observation(inventory_provider(self.sm).get_spool(1))
        rec = {"id": uuid.uuid4().hex, "at": _now(), "job": "cube", "grams": GRAMS, "spool_id": 1, "slot": "A1",
               "observe": False, "outcome": "finished",
               **{k: seen[k] for k in ("inventory_authority", "spool_registered")}}
        usage._write_line(SERIAL, rec)
        return rec

    def used(self) -> float:
        return float(inventory_provider(self.sm).get_spool(1)["used_weight"])

    def interrupted(self, entry: str, route: str, kind: str) -> None:
        """An undo that stops: "pending" (the credit arrived, its answer was lost), "refused" (the inventory said no)
        or "confirmed" (credited, the undo line could not be written)."""
        real_provider, real_line = usage.inventory_provider, usage._write_line

        def provider(sm):
            backend = real_provider(sm)

            class Wrapped:
                def __getattr__(self, name):
                    return getattr(backend, name)

                def record_usage(self, spool, grams):
                    if kind == "refused":
                        raise InventoryError("no", status=409)
                    backend.record_usage(spool, grams)
                    if kind == "pending":
                        raise InventoryError("the answer was lost", status=None, unsure=True)

            return Wrapped()

        def line(serial, rec, **kw):
            if kind == "confirmed" and "undo" in rec:
                raise OSError("the disk is full")
            real_line(serial, rec, **kw)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(usage, "inventory_provider", provider)
            patch.setattr(usage, "_write_line", line)
            status, _ = self.tap(route, entry)
        assert status >= 400

    def convert(self, connection) -> None:
        """Import the files into the database, then run the Hub in ENTERPRISE_PG with the native service on it."""
        import psycopg
        import sw_epg

        paths = config.paths()
        live = core.Source(paths.etc, paths.state, paths.web, self.source.inventory, paths.backups)
        found = import_look._copy(live, self.source.root / "snapshot")
        ci.open_run(connection, RUN, "cut-68", import_registry.ADAPTERS)
        ci.import_all(connection, connection, RUN, found, import_registry.ADAPTERS)
        cluster, dbname = self.request.getfixturevalue("pg_cluster"), self.request.getfixturevalue("pg_db")
        self.monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", "A" * 43 + "=")
        settings = config.split_bootstrap(config.load_files_raw())[1]   # activation stores the Hub's settings
        from spoolwarden import datastore_mode

        if datastore_mode.windows():       # only `read_mode` is patched there: see moved_store_fixtures.moved_pg
            bound = self.monkeypatch
        else:
            bound = pytest.MonkeyPatch()
            self.request.addfinalizer(bound.undo)
        with psycopg.connect(cluster.conninfo(dbname=dbname, user="postgres"), autocommit=True) as root:
            sw_epg._bind(root, dbname, self.source.root / "record", bound)
            with root.transaction(), root.cursor() as cur:
                intake_state_c.save(activation._Tx(cur), config.SETTINGS_DOCUMENT, settings)
        from conftest import _serve

        provider = PostgresStoreProvider()
        self.monkeypatch.setattr(nis, "_installation", lambda: "credit-test")
        serving = _serve(nis.create_app(self.source.inventory / "inventory.db", provider=provider))
        url = next(serving)
        self.request.addfinalizer(lambda: (next(serving, None), provider.close()))
        self.monkeypatch.setattr(inventory_backends, "NATIVE_URL", url)
        config.save({**config.load(), "inventory_url": url})
        self.sm = inventory_backends.configured_client(config.load())
        settlement._active.clear()
        assert usage_ledger.active()
        self.routes()


def _events(connection, entry: str) -> int:
    return connection.execute("SELECT count(*) FROM audit.event WHERE kind = 'usage.recorded'"
                              " AND %s = ANY(value_values)", (entry,)).fetchone()[0]


def _two(first, second) -> list:
    with ThreadPoolExecutor(max_workers=2) as pool:
        return [f.result() for f in (pool.submit(first), pool.submit(second))]


@pytest.mark.parametrize("fixture", FIXTURES)
def test_each_credit_state_before_and_after_a_conversion(fixture, request, connection):
    hub = Hub(request, fixture)
    names = ("pending", "refused", "confirmed", "refused_retried", "confirmed_finished", "ordinary")
    made = {name: hub.entry() for name in names}
    ids = {name: rec["id"] for name, rec in made.items()}

    # before: the three states, each left by an interrupted undo
    for name, route in (("pending", "phone"), ("refused", "page"), ("confirmed", "phone"),
                        ("refused_retried", "phone"), ("confirmed_finished", "page")):
        hub.interrupted(ids[name], route, name.split("_")[0])
    was = hub.used()
    for route in ("page", "phone"):
        status, words = hub.tap(route, ids["pending"])
        assert status == 409 and UNRECONCILED_CREDIT in words, (route, status, words)
    assert hub.used() == was
    assert hub.tap("phone", ids["refused_retried"])[0] == 200 and hub.used() == was - GRAMS      # credited again
    assert hub.tap("page", ids["confirmed_finished"])[0] == 200 and hub.used() == was - GRAMS    # only marked

    hub.convert(connection)
    was = hub.used()

    # pending: blocked on both routes, before anything is kept to be sent, and in the service's own transaction
    sent = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(usage_ledger, "give_back", lambda *a: sent.append(a))
        for route in ("page", "phone"):
            status, words = hub.tap(route, ids["pending"])
            assert status == 409 and UNRECONCILED_CREDIT in words, (route, status, words)
    assert sent == []
    for _ in range(2):
        with pytest.raises(InventoryError) as refused:
            usage_ledger.give_back(SERIAL, made["pending"])
        assert refused.value.status == 409 and UNRECONCILED_CREDIT in str(refused.value.body)
    assert hub.used() == was

    # confirmed: marked undone, never credited again, also when asked twice at once
    for answer in _two(lambda: usage_ledger.give_back(SERIAL, made["confirmed"]),
                       lambda: usage_ledger.give_back(SERIAL, made["confirmed"])):
        assert answer["used_weight"] == was
    assert hub.used() == was
    for route in ("page", "phone"):
        status, words = hub.tap(route, ids["confirmed"])
        assert status == 409 and "undone already" in words

    # refused and an entry of the same run: one credit for two taps at once, none for a repeat
    for count, name in enumerate(("refused", "ordinary"), 1):
        statuses = sorted(s for s, _ in _two(lambda: hub.tap("page", ids[name]), lambda: hub.tap("phone", ids[name])))
        assert statuses == [200, 409]
        assert hub.used() == was - count * GRAMS
        assert hub.tap("phone", ids[name])[0] == 409 and hub.used() == was - count * GRAMS

    # what was finished before the conversion stays finished
    for name in ("refused_retried", "confirmed_finished"):
        for route in ("page", "phone"):
            assert hub.tap(route, ids[name])[0] == 409
    assert hub.used() == was - 2 * GRAMS


@pytest.mark.parametrize("fixture", FIXTURES)
def test_an_owed_event_is_sent_once_after_a_conversion(fixture, request, connection):
    hub = Hub(request, fixture)
    # owed: logged and not reported; unlogged: stopped before the log line; stored: reported, stopped before the mark
    keys = {name: uuid.uuid4().hex for name in ("owed", "unlogged", "stored", "out")}
    for name, key in keys.items():
        print_id = uuid.uuid4().hex
        row = _row(key, print_id, "confirmed", 1)
        row["entry"]["at"] = _now()
        row.update(logged=name != "unlogged", published=name == "out")
        if row["logged"]:
            usage._write_line(SERIAL, row["entry"])
        settlement._save(SERIAL, _plan(print_id, row))
    hub.convert(connection)
    was = hub.used()
    event_sink.emit("usage.recorded", {"type": "printer", "id": SERIAL, "name": "Bench"},     # as if imported
                    {"printer": SERIAL, "entry": keys["stored"], "grams": GRAMS, "spool": 1,
                     "ended": datetime.now(timezone.utc).timestamp()})
    assert [_events(connection, keys[n]) for n in ("owed", "unlogged", "stored")] == [0, 0, 1]

    with pytest.MonkeyPatch.context() as patch:             # the event cannot be stored: it waits
        patch.setattr(event_sink, "emit", lambda *a, **k: None)
        settlement.recover(hub.sm)
    assert _events(connection, keys["owed"]) == 0
    settlement._active.clear()                              # a restart in between
    for _ in range(3):
        settlement.recover(hub.sm)
    assert [_events(connection, keys[n]) for n in ("owed", "unlogged", "stored", "out")] == [1, 1, 1, 0]
    assert hub.used() == was
    assert connection.execute("SELECT count(*) FROM ops.hub_usage_state WHERE kind = 'plan'").fetchone()[0] == 0
