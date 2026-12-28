"""Texts that have to fit the program: where a switch is, what a message says to do, what the guides list."""
import json
from pathlib import Path

import pytest

from spoolwarden import hostaddr, webhooks
from test_w01_webhook_truth import ADD, CLOSED, UNIT, _resolve, _unit

ROOT = Path(__file__).resolve().parents[2]  # the repository
ABOVE = {"en": "above", "de": "oben", "ru": "выше"}  # "above" in each language


def _words(lang):
    return json.loads((ROOT / "strings" / f"{lang}.json").read_text(encoding="utf-8"))


def _doc_line(name, start):
    text = (ROOT / "docs" / name).read_text(encoding="utf-8")
    return next(line for line in text.splitlines() if line.startswith(start))


@pytest.mark.parametrize("lang", list(ABOVE))
def test_the_passphrase_text_names_the_switch_not_its_place(lang):
    words = _words(lang)
    text = words["settings_security_passphrase_explain"]
    assert words["settings_security_passphrase_required_label"] in text and ABOVE[lang] not in text, text


@pytest.mark.parametrize("lang", list(ABOVE))
def test_a_blocked_address_message_names_the_switch(lang):
    words = _words(lang)
    switch = words["settings_security_private_only_label"]
    assert switch in words["hook_blocked"] and "systemctl" not in words["hook_blocked"], words["hook_blocked"]
    held = words.get("hook_blocked_enterprise", "")
    assert "Enterprise" in held and switch not in held and "systemctl" not in held, held


@pytest.mark.parametrize("held", [False, True], ids=["free", "enterprise"])
def test_the_webhook_answers_say_when_enterprise_keeps_the_hub_closed(monkeypatch, held):
    _resolve(monkeypatch, "93.184.216.34")
    _unit(monkeypatch, CLOSED)
    monkeypatch.setattr(hostaddr, "enterprise_holds", lambda cfg: held)
    saved = webhooks.configure(dict(ADD))
    listed = webhooks.view()
    assert saved["blocked"] == UNIT and listed["blocked"] == {saved["id"]: UNIT}
    assert (saved.get("held", False), listed.get("held", False)) == (held, held)


def test_the_hub_manual_links_the_security_settings():
    assert "](security-settings.md)" in _doc_line("hub-manual.md", "9. **Security**")


def test_the_guides_check_rows_name_the_commands_the_rows_name():
    unreachable = _doc_line("enterprise.md", "| Unreachable (`fail`)")
    assert "enterprise db start" in unreachable and "features apply" in unreachable, unreachable
    major = _doc_line("enterprise.md", "| Cluster major old (`warn`)")
    assert "apt install postgresql-" in major and "enterprise db upgrade" in major, major
