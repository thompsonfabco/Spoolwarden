"""NI-6: the root helper saves the D7 switch (`inventory_printer_edits`) and has the listener's policy file rewritten only
when the file does not say what the switch says (an absent key means on). The helper cannot write that file (it is outside
its unit's writable folders), so it starts the apply job, which rewrites it as root (RTA-X0043)."""
from __future__ import annotations

import json

import pytest
from test_setup_page import env  # noqa: F401

from spoolwarden import apply, config, moonraker_takeover
from spoolwarden.helper import _jobs, ops_storage

KEY = "inventory_printer_edits"     # the setting under test


SPEC = {"bind": "0.0.0.0", "clients": ["192.168.50.18"]}      # a listener policy that admits one Klipper printer


@pytest.fixture
def seen(env, tmp_path, monkeypatch):  # noqa: F811
    """What the helper ran: the apply job starts, each of which rewrites the policy file from the saved settings as the
    real job does; the plan check is stubbed out. The Hub has the native listener set up, its policy file saying on."""
    ran = []
    policy = tmp_path / "policy.json"
    monkeypatch.setattr(moonraker_takeover, "POLICY", policy)
    monkeypatch.setattr(_jobs, "_not_applying", lambda: None)
    monkeypatch.setattr(ops_storage, "_plan_error", lambda cfg: None)

    def job(checked=False):
        edits = moonraker_takeover.printer_edits(config.load())
        policy.write_text(json.dumps({"armed": True, **({"printer_edits": True} if edits else {}), **SPEC}), encoding="utf-8")
        ran.append(("policy", edits))

    monkeypatch.setattr(_jobs, "_start_apply", job)
    monkeypatch.setattr(apply, "execute", lambda actions, **k: pytest.fail("the helper wrote outside its folders"))
    cfg = config.load()
    cfg.update(inventory_backend="native", native_moonraker=SPEC)
    config.save(cfg)
    job()
    ran.clear()
    return ran


def test_the_key_applies_only_when_the_listeners_policy_file_must_follow():
    assert ops_storage.GENERAL[KEY][1] is None       # the apply runs only when the listener's policy file must follow


def test_a_change_the_apply_would_refuse_is_not_saved(seen, monkeypatch):
    """The apply a D7 change starts is checked first, like every other setting that applies (nothing is saved)."""
    monkeypatch.setattr(ops_storage, "_plan_error", lambda cfg: "the plan is refused")
    for call in (lambda: ops_storage._general({"key": KEY, "value": False}),
                 lambda: ops_storage._general_group({"values": {KEY: False}})):
        with pytest.raises(Exception, match="the plan is refused"):
            call()
    assert config.load().get(KEY, True) is True and seen == []


def test_a_change_saves_the_key_and_rewrites_the_policy_once(seen):
    cfg = config.load()
    cfg.pop(KEY, None)
    config.save(cfg)
    ops_storage._general({"key": KEY, "value": True})              # absent already means on: nothing changed
    assert config.load()[KEY] is True and seen == []
    ops_storage._general({"key": KEY, "value": False})
    assert config.load()[KEY] is False and seen == [("policy", False)]
    ops_storage._general({"key": KEY, "value": False})             # the same again: the file says so, no second rewrite
    assert seen == [("policy", False)]
    ops_storage._general({"key": KEY, "value": True})
    assert seen == [("policy", False), ("policy", True)]


def test_no_listener_means_no_action_and_a_bad_value_is_refused(seen, monkeypatch):
    cfg = config.load()
    cfg["native_moonraker"] = None                                  # no native listener set up
    config.save(cfg)
    ops_storage._general({"key": KEY, "value": False})
    assert config.load()[KEY] is False and seen == []
    with pytest.raises(Exception):
        ops_storage._general({"key": KEY, "value": "yes"})


def test_the_group_save_rewrites_the_policy_too_and_only_on_a_change(seen):
    cfg = config.load()
    cfg.pop(KEY, None)
    config.save(cfg)
    ops_storage._general_group({"values": {KEY: True, "server_name": "Shop"}})      # absent already means on
    assert seen == [] and config.load()["server_name"] == "Shop"
    ops_storage._general_group({"values": {KEY: False, "server_name": "Shop"}})
    assert config.load()[KEY] is False and seen == [("policy", False)]
    ops_storage._general_group({"values": {"server_name": "Shop 2"}})               # the key is not in the save: no rewrite
    ops_storage._general_group({"values": {KEY: False}})                            # unchanged: none
    assert seen == [("policy", False)]


def test_the_reader_switch_reaches_the_policy_file_also_when_saved_again(seen, monkeypatch):
    """Off and on again through the helper; a save repeated after a rewrite that did not happen still applies."""
    spec = {**SPEC, "nfc_readers": SPEC["clients"]}
    cfg = config.load()
    cfg.update(native_moonraker=spec)
    config.save(cfg)
    policy, ran = moonraker_takeover.POLICY, []

    def job(checked=False):
        off = {} if moonraker_takeover.reader_only(config.load()) else {"reader_only": False}
        policy.write_text(json.dumps({"armed": True, "printer_edits": True, **off, **spec}), encoding="utf-8")
        ran.append(not off)

    job()
    ran.clear()
    monkeypatch.setattr(_jobs, "_start_apply", lambda checked=False: None)      # the first rewrite does not happen
    ops_storage._general({"key": "inventory_reader_only", "value": False})
    monkeypatch.setattr(_jobs, "_start_apply", job)
    ops_storage._general({"key": "inventory_reader_only", "value": False})
    ops_storage._general({"key": "inventory_reader_only", "value": False})
    ops_storage._general_group({"values": {"inventory_reader_only": True}})
    assert ran == [False, True]
