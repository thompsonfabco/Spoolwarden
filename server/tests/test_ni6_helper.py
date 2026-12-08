"""NI-6: the root helper saves the D7 switch (`inventory_printer_edits`) and rewrites the listener's policy file only when
the switch's effective value changes (an absent key means on)."""
from __future__ import annotations

import pytest
from test_setup_page import env  # noqa: F401

from spoolwarden import apply, config, moonraker_takeover
from spoolwarden.helper import _jobs, ops_storage

KEY = "inventory_printer_edits"     # the setting under test


@pytest.fixture
def seen(env, monkeypatch):  # noqa: F811
    """What the helper ran: the policy actions it executed. The apply job and the plan check are stubbed out."""
    ran = []
    monkeypatch.setattr(_jobs, "_not_applying", lambda: None)
    monkeypatch.setattr(_jobs, "_start_apply", lambda checked=False: ran.append("full apply"))
    monkeypatch.setattr(ops_storage, "_plan_error", lambda cfg: None)
    # the real printer_edits reads the key; only the policy action is stubbed, so no real policy file is written
    monkeypatch.setattr(moonraker_takeover, "printer_edits_action", lambda cfg: ("policy", moonraker_takeover.printer_edits(cfg)))
    monkeypatch.setattr(apply, "execute", lambda actions, **k: ran.extend(actions))
    return ran


def test_the_key_is_a_general_setting_with_no_full_apply():
    assert ops_storage.GENERAL[KEY][1] is None       # the policy rewrite is the one light step, as on the command line


def test_a_change_saves_the_key_and_rewrites_the_policy_once(seen):
    cfg = config.load()
    cfg.pop(KEY, None)
    config.save(cfg)
    ops_storage._general({"key": KEY, "value": True})              # absent already means on: nothing changed
    assert config.load()[KEY] is True and seen == []
    ops_storage._general({"key": KEY, "value": False})
    assert config.load()[KEY] is False and seen == [("policy", False)]
    ops_storage._general({"key": KEY, "value": False})             # the same again: no second rewrite
    assert seen == [("policy", False)]
    ops_storage._general({"key": KEY, "value": True})
    assert seen == [("policy", False), ("policy", True)]


def test_no_listener_means_no_action_and_a_bad_value_is_refused(seen, monkeypatch):
    # the real action answers None when no native listener is set up; the stub fixes that case without a policy file
    monkeypatch.setattr(moonraker_takeover, "printer_edits_action", lambda cfg: None)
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
