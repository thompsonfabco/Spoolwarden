"""RTA-X0306: the reader's slot list marks the reserved `auto` row as one that cannot be unloaded, because the unload route
refuses it ("auto cannot be unloaded"); no other row is marked. The reader ignores fields it does not know."""
from __future__ import annotations

from test_reader import app, client, env, kit, queue, sm, token  # noqa: F401 - fixtures of the reader tests


def test_the_auto_row_is_marked_not_unloadable_and_the_route_agrees(app, token, kit):  # noqa: F811
    real_get = kit.get

    def get(path):
        d = real_get(path)
        if path == "/api/printers/SER1":
            d["printer"]["auto_possible"] = True
            d["status"]["auto_possible"] = True
        return d
    kit.get = get
    head = {"X-Auth-Token": token}
    with client(app) as c:
        rows = c.get("/reader/printers/SER1/slots", headers=head).json()
        refused = c.post("/reader/unload", json={"printer": "SER1", "slot": "auto"}, headers=head)
    assert refused.status_code == 400
    assert rows[0]["label"] == "auto" and rows[0].get("can_unload") is False
    assert all(r.get("can_unload", True) is True for r in rows[1:])
