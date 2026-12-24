"""RTA-X0375: turning Enterprise on says that backups stop until a backup password is set."""
import pytest
from test_setup_page import CODE, env  # noqa: F401

from spoolwarden import cli, config, helper as setup_helper
from spoolwarden.backup import policy
from spoolwarden.helper import _jobs as helper_jobs, ops_system


def test_x0375_the_note_names_the_stop_and_the_two_ways_out(env):  # noqa: F811
    note = policy.enterprise_backup_note(frozenset({"server"}), frozenset({"server", "enterprise"}))
    assert len(note) == 1
    assert "backups stop" in note[0] and "sudo spoolwarden backup password" in note[0] and "Backups" in note[0]


def test_x0375_no_note_when_a_password_is_set_or_enterprise_was_already_on(env):  # noqa: F811
    policy.write_password("a long enough password")
    assert policy.enterprise_backup_note(frozenset(), frozenset({"enterprise"})) == []
    policy.password_path().unlink()
    assert policy.enterprise_backup_note(frozenset({"enterprise"}), frozenset({"enterprise", "web"})) == []
    assert policy.enterprise_backup_note(frozenset({"server"}), frozenset({"server", "web"})) == []


def test_x0375_the_page_toggle_reply_carries_the_note(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cli, "_apply_selection", lambda cfg, chosen, ask=None: None)
    monkeypatch.setattr(ops_system, "_plan_error", lambda cfg: None)
    monkeypatch.setattr(config, "save", lambda cfg, **kw: None)
    monkeypatch.setattr(helper_jobs, "_start_apply", lambda checked=False: None)
    r = setup_helper.handle({"op": "module", "code": CODE, "name": "enterprise", "on": True})
    assert r["ok"] is True and any("backups stop" in n for n in r["notes"])


def test_x0375_the_command_line_says_it_too(env, monkeypatch):  # noqa: F811
    from spoolwarden import address_cli, modules
    from spoolwarden.cli import cmd_features, context
    seen = []
    monkeypatch.setattr(context, "_save_and_apply", lambda cfg, notes=(), **_: seen.extend(notes) or 0)
    monkeypatch.setattr(address_cli, "after_features", lambda *a, **k: None)
    cfg = config.load()
    cfg["modules"] = {n: n in ("server", "enterprise") for n in modules.MODULES}
    assert cmd_features._features_report(cfg, frozenset({"server"}), {"enterprise"}, read=cfg) == 0
    assert any("backups stop" in n for n in seen)
