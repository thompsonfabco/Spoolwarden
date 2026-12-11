"""MR-AT-X0109: the Production texts (prod_*) are translated in the de and ru packs that claim to be complete (RTA-X0109).
A value equal to its English text is allowed only when it is a bare template or a word that is the same in that language."""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]    # the repository root (strings/ and server/ are under it)
SAME_IN = {                      # language -> keys whose text is right as it stands
    "de": {"prod_pool", "prod_online", "prod_offline"},         # German uses Pool, Online and Offline as they are
    "ru": set(),
}
TEMPLATES = {"prod_wo_priority_aged", "prod_wo_priority", "prod_wo_counts"}   # only placeholders and punctuation to translate


def _pack(lang: str) -> dict:
    return json.loads((ROOT / "strings" / f"{lang}.json").read_text(encoding="utf-8"))


def test_the_production_texts_are_translated():
    en = _pack("en")
    for lang in ("de", "ru"):
        pack = _pack(lang)
        left = [k for k, v in en.items() if k.startswith("prod_") and isinstance(v, str) and pack[k] == v and re.search(r"[A-Za-z]{3}", v)
                and k not in SAME_IN[lang] and k not in TEMPLATES]
        assert not left, f"{lang}: {len(left)} Production texts are still English: {left[:10]}"
