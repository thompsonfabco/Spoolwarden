"""RTA-X0224: turning the Label Reader's Cloud (`ai_intake`) on in the Features drawer warned of nothing while no
Anthropic API key was set; it then read no labels. The preview the drawer shows now carries a note saying the key is
missing and where to set it. The switch is not refused (v0.8.2 turns it on without a key, and so does this); with a
key set, when turning it off, or for another feature, the notes are as before."""
from __future__ import annotations

from test_setup_page import Helper, app, client, env, helper, manager  # noqa: F401  (fixtures)

from spoolwarden import config, modules
from spoolwarden.cli import common

NOTE = "No Anthropic API key is set"  # the part of the note the checks look for


def _preview(app, name):  # noqa: F811
    r = client(app).get(f"/setup/api/modules/preview?name={name}")
    assert r.status_code == 200
    return r.json()


def test_turning_cloud_on_without_a_key_says_so(app):  # noqa: F811
    pv = _preview(app, "ai_intake")
    assert pv["on"] is True and pv["refused"] is None and pv["needs"] == []
    notes = [n for n in pv["notes"] if NOTE in n]
    assert len(notes) == 1 and "Settings" in notes[0] and "Label Reader" in notes[0]


def test_with_a_key_or_for_another_feature_no_such_note(app):  # noqa: F811
    assert not any(NOTE in n for n in _preview(app, "library")["notes"])
    key = config.paths().etc / common.KEY_FILE
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_text("sk-ant-example", encoding="utf-8")
    assert not any(NOTE in n for n in _preview(app, "ai_intake")["notes"])


def test_turning_cloud_off_gives_no_such_note(app):  # noqa: F811
    cfg = config.load()
    cfg["modules"]["ai_intake"] = True
    config.save(cfg)
    assert "ai_intake" in modules.enabled(config.load())
    pv = _preview(app, "ai_intake")
    assert pv["on"] is False and not any(NOTE in n for n in pv["notes"])
