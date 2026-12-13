"""MR-AT-W4L-X0226: the Turn-off drawer says what each feature it turns off keeps, in the page's own words: the Hub's preview
names a text key per feature (`kept`, lane srv-a's contract), the page says that key's text with the feature's title, falls
back to the Hub's English sentence for a key it does not know, and says nothing of the kind when the Hub sends no `kept`
(RTA-X0226). Real Hub page. Transport controls: Enterprise on in the state answer, and the preview of turning it off with
`kept` entries whose English `text` differs from the page's strings (so a line passed through is told from a translated one)."""
from __future__ import annotations

import json

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

KEPT = [  # the preview's `kept`: two known keys and one the page does not know
    {"module": "enterprise", "key": "module_kept_enterprise", "text": "HUB TEXT enterprise"},
    {"module": "web", "key": "module_kept_settings", "text": "HUB TEXT web"},
    {"module": "enterprise", "key": "module_kept_future", "text": "Hub sentence for a key the page does not know."},
]

# transport controls: Enterprise on; the preview of turning it off answers with `kept` = %KEPT% (`null` leaves it out)
ARM = """
const kept = %KEPT%;
window.__patch["GET /setup/api/state"] = (j) => ({ ...j, modules: (j.modules || []).map((m) => (m.name === "enterprise" ? { ...m, on: true } : m)) });
window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];
window.__fake["GET /setup/api/modules/preview"] = () => ({ json: { name: "enterprise", on: false, notes: [], after: ["server"], needs: [], refused: null, ...(kept === null ? {} : { kept }) } });
"""

# the page script: opens Enterprise's Turn-off drawer from Features and reads its lines
DRIVE = """
location.hash = "#features";
await pageUp();
await unlockWithCode();
(await until(() => $('.coll--features [data-key="enterprise"] button'), "the Enterprise row")).click();
await until(() => $('dialog[open].dialog--drawer [data-action="confirm"]:not([aria-disabled])'), "the drawer read");
const d = $("dialog[open].dialog--drawer");
return { kept: $$("[data-kept]", d).map((p) => p.textContent.trim()), text: d.textContent };
"""


def _run(hub, tmp_path, name, kept):
    return drive(hub + "#features", tmp_path, name, DRIVE, ARM.replace("%KEPT%", json.dumps(kept)))


def _tail(key):  # the page's text of `key` after its {title}
    return T(key).split("{title}", 1)[1]


def test_the_drawer_says_what_is_kept_in_the_pages_words(hub, tmp_path):
    out = _run(hub, tmp_path, "w4lx0226kept", KEPT)
    assert len(out["kept"]) == 3, out
    assert out["kept"][0].endswith(_tail("module_kept_enterprise")), out["kept"]
    assert out["kept"][1].endswith(_tail("module_kept_settings")), out["kept"]
    assert out["kept"][2] == KEPT[2]["text"], out["kept"]
    assert "HUB TEXT" not in out["text"], "a known key was shown in the Hub's English, not translated"


def test_an_older_hub_without_kept_shows_no_such_lines(hub, tmp_path):
    out = _run(hub, tmp_path, "w4lx0226old", None)
    assert out["kept"] == [], out
