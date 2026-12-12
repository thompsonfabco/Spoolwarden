"""The D7 switch reaches the listener's policy file even when an earlier save could not rewrite it: the page's helper
starts the apply job (it cannot write that file), and every writer compares the file, not the value before the save
(RTA-X0043)."""
from __future__ import annotations

import errno
import json

import pytest
from test_setup_page import env  # noqa: F401  (a Hub's folders and settings, the apply start recorded)

from spoolwarden import apply, config, moonraker_takeover as takeover
from spoolwarden.helper import _jobs, ops_storage

SPEC = {"bind": "0.0.0.0", "clients": ["192.168.50.18"]}      # a listener policy that admits one Klipper printer


@pytest.fixture
def listener(env, tmp_path, monkeypatch):  # noqa: F811
    """A native Hub with the listener set up, its policy file saying printer edits are on; the helper's writes outside
    its folders fail as under its unit's ProtectSystem=strict. The apply starts recorded."""
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"armed": True, "printer_edits": True, **SPEC}), encoding="utf-8")
    monkeypatch.setattr(takeover, "POLICY", policy)
    cfg = config.load()
    cfg.update(inventory_backend="native", native_moonraker=SPEC, inventory_printer_edits=True)
    config.save(cfg)
    monkeypatch.setattr(_jobs, "_not_applying", lambda: None)

    def read_only(actions):
        raise OSError(errno.EROFS, "Read-only file system", str(policy))

    monkeypatch.setattr(apply, "execute", read_only)
    return env


def _save_edits_off():
    try:
        return ops_storage._general({"key": "inventory_printer_edits", "value": False})
    except Exception as e:      # noqa: BLE001 - the 0.8.1 helper answered the first save with a 500
        return e


def test_x0043_a_repeated_save_after_a_failed_rewrite_still_reaches_the_listener(listener):
    _save_edits_off()
    second = _save_edits_off()
    assert isinstance(second, dict) and second["applies"] is True
    assert len(listener) == 2               # each save started the apply job, which rewrites the policy as root
    assert config.load()["inventory_printer_edits"] is False


def test_x0043_a_save_that_matches_the_policy_file_starts_nothing(listener):
    r = ops_storage._general({"key": "inventory_printer_edits", "value": True})
    assert r["applies"] is False and listener == []
