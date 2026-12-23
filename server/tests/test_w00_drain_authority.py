"""Exercise the PostgreSQL drain verdict through helper and ordinary settings saves."""
from contextlib import contextmanager
from uuid import uuid4

import pytest

from fakes.hub_settings import NATIVE
from spoolwarden import config, modules
from spoolwarden.enterprise import store
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import handles
from spoolwarden.enterprise.store.errors import PermissionDenied, StoreUnavailable
from spoolwarden.helper import ops_system, tx
from spoolwarden.plugins.print_management import service
from test_print_management_feature import _cfg


def _persisted():
    return (config._file().read_bytes(), config._xml_file().read_bytes(), config.print_management_activation())


def test_nonroot_cannot_select_helper_for_drain(monkeypatch):
    monkeypatch.setattr(helper_client, "root_process", lambda: False)
    monkeypatch.setattr(store, "get", lambda *a, **kw: pytest.fail("unexpected store access"))
    off = {"modules": {"server": True, "enterprise": True}}
    with pytest.raises(modules.ModuleError, match="cannot verify") as caught:
        service.validate_transition(_cfg(draining=True), off, from_helper=True)
    assert isinstance(caught.value.__cause__, PermissionDenied)


@pytest.mark.parametrize("caller", ["module", "mode", "service"])
@pytest.mark.parametrize("phase,reason", [
    ("missing", "draining"),
    ("guard", "unresolved"),
    ("recovery", "unresolved"),
    ("unavailable", "cannot verify"),
    ("clear", None),
])
def test_drain_save_authority(pg_store, pg_role_conn, tmp_path, monkeypatch, caller, phase, reason):
    db = pg_role_conn("sw_owner", autocommit=True)
    db.execute("UPDATE production.control SET admission_open=false, recovery_hold=%s WHERE singleton",
               (phase == "recovery",))
    if phase == "guard":
        db.execute("INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision) "
                   "VALUES ('fixture','owner',0,1)")
        db.execute("INSERT INTO production.work_guard VALUES (%s,'fixture','active')", (uuid4(),))
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    starts, emitted = [], []
    monkeypatch.setattr(ops_system._jobs, "_not_applying", lambda: None)
    monkeypatch.setattr(ops_system._jobs, "_start_apply", lambda **kw: starts.append(kw))
    monkeypatch.setattr(ops_system, "_emit_settings_changed", lambda **kw: emitted.append(kw))
    monkeypatch.setattr(config, "_audit_module_off", lambda cfg: None)
    config.save(dict(_cfg(draining=phase != "missing"), **NATIVE))
    before = _persisted()
    assert before[2] is not None
    if caller != "service":
        monkeypatch.setattr(helper_client, "root_process", lambda: True)
        assert tx._store() is store.get("helper")
    else:
        monkeypatch.setattr(helper_client, "root_process", lambda: False)   # the Hub; the trust fixture stands in for root
    selected, roles = [], []
    verify = handles.ReadHandle.production_drain_clear
    open_read = handles.ReadHandle._open_read_tx

    def check(self):
        selected.append(next(key for key in ("service", "helper") if self is store.get(key).read))
        if phase == "unavailable":
            raise StoreUnavailable("verification unavailable")
        return verify(self)

    @contextmanager
    def trace(self, **kwargs):
        with open_read(self, **kwargs) as (conn, cur):
            if selected:
                cur.execute("SELECT session_user,current_user")
                roles.append(cur.fetchone())
            yield conn, cur

    monkeypatch.setattr(handles.ReadHandle, "production_drain_clear", check)
    monkeypatch.setattr(handles.ReadHandle, "_open_read_tx", trace)
    off = dict(NATIVE, modules={"server": True, "enterprise": True})
    if caller == "mode":
        # Current Hub presets retain opted-in features. Supply a selection that drops
        # Print Management so this path exercises the real mode save and drain gate.
        monkeypatch.setattr(modules, "set_mode", lambda cfg, mode, say: off)

    def disable():
        if caller == "module":
            return ops_system._module({"name": "print_management", "on": False})
        if caller == "mode":
            return ops_system._mode({"mode": "hub"})
        return config.save(off)

    if reason:
        error = modules.ModuleError if caller == "service" else ops_system.Refused
        with pytest.raises(error, match=reason) as caught:
            disable()
        if caller != "service":
            assert caught.value.status == 409
        assert _persisted() == before
        assert not starts and not emitted
    else:
        result = disable()
        if caller != "service":
            assert result["changed"] is True
            assert starts == [{"checked": True}] and len(emitted) == 1
        else:
            assert not starts and not emitted
        assert config.print_management_activation() is None
    config._invalidate_load_cache()
    assert ("print_management" in modules.enabled(config.load())) == bool(reason)
    assert ("print_management" in modules.enabled(config.load_raw())) == bool(reason)
    expected = "service" if caller == "service" else "helper"
    assert selected == ([] if phase == "missing" else [expected])
    if phase in ("missing", "unavailable"):
        assert not roles
    else:
        role = f"sw_{expected}_r"
        assert roles[0] == (role, role)
