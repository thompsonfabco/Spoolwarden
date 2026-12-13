"""RTA-X0375 (server half): the backups list says when backups are stalled, so the page can say why no backup is
written: Enterprise is on and no backup password is set (every backup is refused then, by hand and nightly)."""
from __future__ import annotations

import anyio
import pytest

from spoolwarden import backup, config
from spoolwarden.backup import archive
from spoolwarden.helper import ops_backup
from spoolwarden.setup_console import backup_tab


@pytest.fixture
def listing(monkeypatch, tmp_path):
    monkeypatch.setattr(backup, "listing", lambda: [])
    monkeypatch.setattr(backup, "keep_days", lambda cfg: 14)
    monkeypatch.setattr(backup, "backups_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "load", lambda *a, **k: {})

    def run(modules_on, password):
        monkeypatch.setattr(archive, "_modules_here", lambda: frozenset(modules_on))
        monkeypatch.setattr(backup, "password_set", lambda: password)
        monkeypatch.setattr("spoolwarden.backup.policy.password_set", lambda: password)
        return ops_backup._backup_list({})
    return run


def test_x0375_enterprise_on_without_a_password_is_stalled(listing):
    assert listing({"server", "enterprise"}, False)["backups_stalled"] is True


@pytest.mark.parametrize("modules_on,password", [({"server"}, False), ({"server", "enterprise"}, True),
                                                 ({"server"}, True)])
def test_x0375_otherwise_backups_are_not_stalled(listing, modules_on, password):
    assert listing(modules_on, password)["backups_stalled"] is False


def test_x0375_the_page_route_passes_the_flag_on():
    class Page:
        def guard(self, fn, **_kw):
            return fn

        async def _helper(self, req):
            return {"backups": [], "keep_days": 14, "folder": "/b", "password_set": False, "backups_stalled": True}

    listing = next(fn for path, fn, method in backup_tab.routes(Page()) if path == "/backups/list")
    got = anyio.run(listing, None, {})
    assert got["backups_stalled"] is True and got["password_set"] is False


def test_x0375_an_older_helper_without_the_flag_reads_as_not_stalled():
    class Page:
        def guard(self, fn, **_kw):
            return fn

        async def _helper(self, req):
            return {"backups": [], "keep_days": 14, "folder": "/b"}

    listing = next(fn for path, fn, method in backup_tab.routes(Page()) if path == "/backups/list")
    assert anyio.run(listing, None, {})["backups_stalled"] is False
