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
