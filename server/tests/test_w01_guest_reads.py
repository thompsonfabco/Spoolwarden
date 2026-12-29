"""Every read and change of the phone web app and of the phone app, run against a filled converted store with the
database roles of the process that serves it: PostgreSQL refuses none and no answer is a server error."""
from __future__ import annotations

import io
import re
import types

import httpx
import pytest
from starlette.routing import Mount, Route
from starlette.testclient import TestClient

from spoolwarden import api, config, datastore_mode, moved_store, pairing
from spoolwarden.inventory_client import InventoryClient
from sw_epg import TEST_KEY, _bind
from test_w01_guest_faults import refused_by_database  # noqa: F401  (fixture)

pytestmark = pytest.mark.datastore_record     # each test binds its own converted database

ORIGIN = "https://hub.local:8712"    # the web app's public address in these settings
HOME = "192.168.1.20"                # a caller on the home network
STREAMS = ("stream", "camera", "/mcp", "/ws", "live", "{id}/events")   # path parts of answers that never end
# the values put in place of a path's parameters
PARAMS = {"id": "1", "spool_id": "1", "n": "1", "name": "en", "hid": "h1", "cid": "c1", "event": "1", "pid": "p1",
          "printer_id": "p1", "device_id": "dev1", "vendor_id": "1", "entity": "spool", "job": "j1", "job_id": "j1"}
# bodies that get a change past its first check, by path; any other change sends {}
BODIES = {
    "/intake/api/spools/{id:int}": {"remaining": 900, "dry_run": False},
    "/intake/api/alerts": {"enabled": True},
    "/intake/api/line_add": {"filament_id": 1, "count": 1},
    "/api/spools/{id:int}": {"remaining": 800, "dry_run": False},
}

# reads that end in a server error because the fake inventory lacks the route the real service has
FAKE_LACKS = {("GET", "/setup/api/analytics")}


class _Hub:
    """The paired Hub's API as the web unit calls it: it answers nothing, so only the web unit's own reads run."""

    def get(self, path, *, bearer=None, timeout=None):
        return {"events": [], "conditions": []}

    def raw(self, path, **_kw):
        return 200, {}, io.BytesIO(b"<svg/>")

    def post(self, path, body=None):
        return {"ok": True}

    patch = delete = put = post     # every other method answers the same


@pytest.fixture
def inventory(fake_inventory, inventory_api):
    """The built-in inventory with one vendor, filament and spool."""
    for kind, body in (("vendor", {"name": "Acme"}), ("filament", {"name": "PLA", "vendor_id": 1, "material": "PLA",
                       "density": 1.24, "diameter": 1.75, "weight": 1000}), ("spool", {"filament_id": 1})):
        httpx.post(f"{fake_inventory}/{inventory_api.strip('/')}/{kind}", json=body).raise_for_status()
    return InventoryClient(fake_inventory)


def _converted(request, login):
    """The `login` database as a converted installation: bound to this host, holding no dummy rows."""
    import psycopg

    dbname, cluster = request.getfixturevalue(login), request.getfixturevalue("pg_cluster")
    monkeypatch, tmp_path = request.getfixturevalue("monkeypatch"), request.getfixturevalue("tmp_path")
    for name in ("state", "opt", "web"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", TEST_KEY)
    with psycopg.connect(cluster.conninfo(dbname=dbname, user="postgres"), autocommit=True) as connection:
        connection.execute("INSERT INTO printer.registry (printer_id, family, body) VALUES ('p1', 'moonraker', %s)",
                           ('{"id": "p1", "name": "Ender", "host": "10.0.0.5"}',))
        _bind(connection, dbname, tmp_path, monkeypatch)


@pytest.fixture
def web_store(request):
    _converted(request, "pg_web_db")
    yield
    datastore_mode.forget_cache()


@pytest.fixture
def hub_store(request):
    _converted(request, "pg_hub_db")
    yield
    datastore_mode.forget_cache()


def _starlette(app):
    """The Starlette app inside the web unit's caller checks (each of those is a function that holds the next)."""
    seen = [app]
    while seen:
        found = seen.pop(0)
        if hasattr(found, "routes"):
            return found
        if isinstance(found, types.FunctionType):
            seen += [cell.cell_contents for cell in found.__closure__ or ()]
        elif hasattr(found, "app"):
            seen.append(found.app)
    raise AssertionError("no routes found")


def _routes(app, prefix=""):
    app = _starlette(app)
    for route in app.routes:
        if isinstance(route, Mount):
            if hasattr(route.app, "routes"):
                yield from _routes(route.app, prefix + route.path)
        elif isinstance(route, Route):
            for method in sorted(route.methods or ()):
                if method not in ("HEAD", "OPTIONS"):
                    yield method, prefix + route.path


def _sweep(client, app, headers):
    """One call of every route; {(method, path): status}."""
    found = {}
    # reads first; what ends the caller's own access (sign-out, removals) last
    order = lambda r: (r[0] != "GET", r[0] == "DELETE" or "logout" in r[1], r[1], r[0])
    for method, path in sorted(set(_routes(app)), key=order):
        if any(part in path for part in STREAMS):
            continue
        url = re.sub(r"\{(\w+)(?::\w+)?\}", lambda m: PARAMS.get(m[1], "1"), path)
        body = None if method == "GET" else BODIES.get(path, {})
        found[method, path] = client.request(method, url, json=body, headers=headers).status_code
    return found


def _report(found, refused):
    """The list of routes with their answers, shown with -s."""
    for (method, path), status in found.items():
        print(f"SWEEP {status} {method} {path}")
    for line in refused:
        print("REFUSED", line)


def test_the_web_app_asks_nothing_its_role_may_not(web_store, inventory, refused_by_database, tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    from spoolwarden.web import app as web_app, auth

    monkeypatch.setattr(moved_store, "_NAMED", "web")     # as web/__main__ names the process
    cfg = dict(config.load(), modules={"server": True, "web": True, "enterprise": True},
               web={"public_url": ORIGIN, "lan": ["192.168.1.0/24"]})
    app = web_app.build_app(cfg, sm=inventory, store=auth.Store(web_app.oauth_file()), kit_api=_Hub())
    with TestClient(app, base_url=ORIGIN, client=(HOME, 50000), raise_server_exceptions=False,
                    follow_redirects=False) as client:
        found = _sweep(client, app, {"Origin": ORIGIN})
    refused = refused_by_database()
    _report(found, refused)
    assert refused == []
    assert found["GET", "/intake/api/spools"] == 200 and found["GET", "/intake/api/spools/{id:int}"] == 200
    assert found["POST", "/intake/api/spools/{id:int}"] == 200      # a weight change
    assert [r for r, status in found.items() if status == 500] == []


def test_the_phone_apps_routes_ask_nothing_the_hubs_role_may_not(hub_store, inventory, refused_by_database, tmp_path,
                                                                 monkeypatch):
    monkeypatch.setattr(moved_store, "_NAMED", "service")
    pairing.make_cert("hub.local", ["127.0.0.1"], config.paths().etc)
    token = pairing.redeem_code(pairing.issue("phone"))
    app = api.create_app(sm=inventory)
    with TestClient(app, base_url="https://hub.local:8710", client=(HOME, 50000),
                    raise_server_exceptions=False, follow_redirects=False) as client:
        found = _sweep(client, app, {"Authorization": f"Bearer {token}"})
    refused = refused_by_database()
    _report(found, refused)
    assert refused == []
    assert found["GET", "/api/spools"] == 200 and found["GET", "/api/spools/{id:int}"] == 200
    assert found["PATCH", "/api/spools/{id:int}"] == 200            # a weight change
    assert [r for r, status in found.items() if status == 500 and r not in FAKE_LACKS] == []
