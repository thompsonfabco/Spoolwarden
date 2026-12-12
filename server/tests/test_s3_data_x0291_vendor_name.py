"""RTA-X0291: the console's vendor edit does not send an empty name to the inventory."""
from test_ni6_console import app, env, inv, rec  # noqa: F401
from test_setup_page import client, post


def test_x0291_an_empty_or_blank_vendor_name_is_refused(app, inv):
    c = client(app)
    for name in ("", "   ", None, 5):
        r = post(c, "inventory/vendors/1", {"name": name})
        assert r.status_code == 400 and r.json().get("field") == "name", (name, r.status_code, r.text)
    assert not [call for call in inv.calls if call[0] == "PATCH"]


def test_x0291_an_edit_without_a_name_still_goes_through(app, inv):
    r = post(client(app), "inventory/vendors/1", {"comment": "kept"})
    assert r.status_code == 200 and ("PATCH", "vendor/1", {"comment": "kept"}) in inv.calls


def test_x0291_the_cli_refuses_a_blank_vendor_name_before_sending(monkeypatch):
    """`spoolwarden vendor edit 1 --name ""` sent {"name": ""} to the inventory; it is a usage error now, as the
    console's and the Hub API's edit refuse it. A comment-only edit still goes through."""
    from spoolwarden.cli import cmd_inventory, context, output
    sent = []

    class Client:
        def patch(self, path, body):
            sent.append((path, body))
            return {}

    monkeypatch.setattr(cmd_inventory, "_client", lambda: Client())
    monkeypatch.setattr(context, "_hub_audit", lambda *a, **k: None)
    for name in ("", "   "):
        assert cmd_inventory.cmd_vendor_edit(1, name, None) == output.USAGE
    assert sent == []
    assert cmd_inventory.cmd_vendor_edit(1, None, "kept") == 0
    assert sent == [("vendor/1", {"comment": "kept"})]
