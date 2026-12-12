"""RTA-X0301: the restore summary of an uploaded backup says whether it holds the built-in inventory, which the page
reads (`s.spoolman || s.native_inventory`) to say that the restore brings the inventory back."""
from __future__ import annotations

from test_console_backup import _upload, app  # noqa: F401
from test_setup_page import env  # noqa: F401

from spoolwarden import backup


def test_x0301_the_restore_summary_says_it_holds_the_built_in_inventory(app):  # noqa: F811
    z = backup.create()
    r = _upload(app, z.read_bytes())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["native_inventory"] is True and body["spoolman"] is False
