"""The phone web app's twins of the inventory routes: each passes on to its Hub route, keeps the Hub's refusal, and the
delete's 204 stays a 204. No network, no Hub: the Hub client is a fake that records what it was asked."""
from __future__ import annotations

import pytest

pytest.importorskip("mcp")

from spoolwarden.web.slots import SlotError  # noqa: E402
from test_web_printers import FakeKit, H, env, make_app, signed  # noqa: E402,F401


class InventoryKit(FakeKit):
    def __init__(self):
        super().__init__()
        self.refuse: SlotError | None = None      # raised by every inventory call when set

    def _inv(self, *call):
        self._check()
        self.calls.append(call)
        if self.refuse:
            raise self.refuse

    def get(self, path):
        if path.startswith("/api/inventory/"):
            self._inv("GET", path)
            return {"currency": "EUR"} if path.endswith("currency") else {"path": path}
        return super().get(path)

    def post(self, path, body):
        if path.startswith(("/api/inventory/", "/api/demo/start")):
            self._inv("POST", path, body)
            return {"demo": True} if "demo" in path else [{"key": "k"}]
        return super().post(path, body)

    def put(self, path, body):
        self._inv("PUT", path, body)
        return {"currency": body["currency"]}

    def patch(self, path, body):
        self._inv("PATCH", path, body)
        return {"id": 1, **body}

    def delete(self, path):
        self._inv("DELETE", path)
        return None


def test_reads_pass_on_to_their_hub_routes(env):
    kit = InventoryKit()
    c = signed(make_app(env, kit))
    for twin, hub in (("state", "state"), ("report", "report"), ("fields/spool", "fields/spool"), ("currency", "currency")):
        assert c.get(f"/intake/api/inventory/{twin}").status_code == 200
        assert ("GET", f"/api/inventory/{hub}") in kit.calls


def test_writes_pass_on_with_their_methods_and_a_delete_stays_204(env):
    kit = InventoryKit()
    c = signed(make_app(env, kit))
    assert c.post("/intake/api/inventory/fields/spool/box", headers=H, json={"name": "Box"}).json() == [{"key": "k"}]
    assert c.put("/intake/api/inventory/currency", headers=H, json={"currency": "USD"}).json() == {"currency": "USD"}
    assert c.patch("/intake/api/vendors/4", headers=H, json={"name": "A"}).json()["name"] == "A"
    for path in ("/intake/api/filaments/5", "/intake/api/vendors/6"):
        r = c.delete(path, headers=H)
        assert r.status_code == 204 and r.content == b""
    assert c.post("/intake/api/demo/start", headers=H, json={}).json() == {"demo": True}
    assert ("POST", "/api/inventory/fields/spool/box", {"name": "Box"}) in kit.calls
    assert ("PUT", "/api/inventory/currency", {"currency": "USD"}) in kit.calls
    assert ("DELETE", "/api/filaments/5") in kit.calls and ("DELETE", "/api/vendors/6") in kit.calls
    assert ("POST", "/api/demo/start", {}) in kit.calls


def test_the_hubs_refusal_is_kept_with_its_code(env):
    kit = InventoryKit()
    kit.refuse = SlotError("still used", code="in_use", http=409)
    c = signed(make_app(env, kit))
    r = c.delete("/intake/api/filaments/5", headers=H)
    assert r.status_code == 409 and r.json()["error"] == "in_use"
    kit.refuse = SlotError("no", code="not_empty", http=409)
    assert c.post("/intake/api/demo/start", headers=H, json={}).json()["error"] == "not_empty"


def test_a_delete_and_a_put_need_the_apps_origin(env):
    kit = InventoryKit()
    c = signed(make_app(env, kit))
    assert c.delete("/intake/api/vendors/6").status_code == 403
    assert c.put("/intake/api/inventory/currency", json={"currency": "USD"}).status_code == 403
    assert not [x for x in kit.calls if x[0] in ("DELETE", "PUT")]


def test_the_downloads_take_the_new_set_name(env):
    kit = InventoryKit()
    kit.raw = lambda path: (200, "text/csv", __import__("io").BytesIO(b"id\n1\n"))
    c = signed(make_app(env, kit))
    for name in ("inventory-spools.csv", "spoolman-spools.csv"):
        r = c.get(f"/intake/api/export/{name}")
        assert r.status_code == 200 and name in r.headers["content-disposition"]
