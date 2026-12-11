"""MR-AT-X0211: the web app's discard question names no phone (it is also asked in a desktop browser) (RTA-X0211). Source check of the catalogue."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # the repository root

def test_the_discard_question_of_the_web_app_names_no_phone():
    for lang, words in (("en", ("phone",)), ("de", ("Smartphone", "Handy", "Telefon")), ("ru", ("телефон",))):
        forms = json.loads((ROOT / "strings" / f"{lang}.json").read_text("utf-8"))["add_draft_discard_body"]
        for form, said in forms.items():
            assert not any(w in said for w in words), (lang, form, said)

