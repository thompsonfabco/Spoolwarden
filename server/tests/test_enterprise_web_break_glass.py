"""Break-glass is the service's and the helper's switch, never the web unit's (revision 5 §10.2: "the service and
helper read it"). With the database down the internet-facing web unit answers 503 `ent_db_unavailable` (§10.1); a
break-glass file never turns its Enterprise login off, and the web user gets no read on the file."""
from __future__ import annotations

import ast
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import config, web_access
from spoolwarden.enterprise import store as ent_store
from spoolwarden.enterprise.store import break_glass
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.enterprise.store.types import PublicPolicyRow

PKG = Path(__file__).resolve().parents[1] / "spoolwarden"


class _Read:
    def __init__(self, toggles_on: frozenset[str] = frozenset(), error: Exception | None = None):
        self.toggles_on, self.error = toggles_on, error

    def public_policy(self) -> PublicPolicyRow:
        if self.error is not None:
            raise self.error
        return PublicPolicyRow(version=1, toggles_on=self.toggles_on, admins_local_only=False,
                               active_admin_exists=True)


def _stores(monkeypatch, read: _Read) -> list[str]:
    asked: list[str] = []

    def get(process: str = "service"):
        asked.append(process)
        return SimpleNamespace(read=read)
    monkeypatch.setattr(ent_store, "get", get)
    return asked


def _enterprise_on() -> dict:
    cfg = config.load()
    cfg["modules"] = {"server": True, "web": True, "enterprise": True}
    config.save(cfg)
    return cfg


def test_the_web_units_login_check_ignores_break_glass_and_fails_closed(monkeypatch):
    pytest.importorskip("mcp")
    from spoolwarden.web import app as web_app
    _enterprise_on()
    monkeypatch.setattr(break_glass, "is_active", lambda: True)
    read = _Read(error=StoreUnavailable("db down"))
    asked = _stores(monkeypatch, read)
    with pytest.raises(StoreUnavailable):              # the /login route turns this into 503 ent_db_unavailable
        web_app.enterprise_login_required()
    assert asked == ["web"]
    read.error, read.toggles_on = None, frozenset({"multiuser_login"})
    assert web_app.enterprise_login_required() is True, "break-glass turned the relay's Enterprise login off"


def test_the_intake_apps_policy_read_in_the_web_unit_ignores_break_glass(monkeypatch):
    from spoolwarden.web.intake import IntakeApp
    cfg = _enterprise_on()
    monkeypatch.setattr(break_glass, "is_active", lambda: True)
    read = _Read(error=StoreUnavailable("db down"))
    _stores(monkeypatch, read)
    web = SimpleNamespace(tools=SimpleNamespace(cfg=lambda: cfg), _store_process="web")
    with pytest.raises(StoreUnavailable):
        IntakeApp._public_policy(web)
    read.error, read.toggles_on = None, frozenset({"multiuser_login"})
    assert IntakeApp._public_policy(web).toggles_on == frozenset({"multiuser_login"})
    # the kit service itself still honours the switch (§10.2)
    service = SimpleNamespace(tools=SimpleNamespace(cfg=lambda: cfg), _store_process="service")
    assert IntakeApp._public_policy(service) is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX folders opened without following links")
def test_the_web_user_gets_no_read_on_the_break_glass_file(monkeypatch):
    ent = config.paths().etc / "enterprise"
    ent.mkdir(parents=True, exist_ok=True)
    for name in ("database.xml", "restore-pending.xml", "break-glass.xml"):
        (ent / name).write_text("<x/>\n", encoding="utf-8")
    granted: list[str] = []

    def grant_at(dfd, name, users, default=None, *, tree=False, where=None):
        granted.append(Path(str(where)).as_posix())
        return True
    monkeypatch.setattr(web_access.acl, "supported", lambda: True)
    monkeypatch.setattr(web_access.acl, "grant_at", grant_at)
    monkeypatch.setattr(web_access, "_revoke_old_slot_token", lambda uid: None)
    web_access.grant(54321, 4242)
    assert any(p.endswith("enterprise/database.xml") for p in granted), granted
    assert any(p.endswith("enterprise/restore-pending.xml") for p in granted), granted
    assert not any(p.endswith("break-glass.xml") for p in granted), granted


def test_the_break_glass_writer_gives_the_web_user_no_read():
    tree = ast.parse((PKG / "enterprise" / "store" / "break_glass.py").read_text(encoding="utf-8"))
    calls = [n.func.attr for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
    assert "grant_web_read" not in calls
