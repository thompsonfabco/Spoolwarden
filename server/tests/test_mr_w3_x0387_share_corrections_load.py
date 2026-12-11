"""RTA-X0387: the Settings switch "Share corrections" says so when its state cannot be loaded.

setup_corrections.js read the reader's state with `api("settings/local-intake").then(known, (e) => known(e.data))`:
a refusal without data (the Hub did not answer, or answered with no reader state) enabled the switch with no line at
all. Such a refusal now paints the `no_answer` line (which also keeps the switch off). No browser here: this reads
the page's source (the browser run is not done)."""
from __future__ import annotations

import re
from pathlib import Path

JS = Path(__file__).resolve().parents[1] / "spoolwarden" / "setup_static" / "setup_corrections.js"  # the page module under test


def test_a_refusal_without_reader_state_paints_no_answer():
    src = JS.read_text(encoding="utf-8")
    call = re.search(r'api\("settings/local-intake"\)\.then\(known, (.+)\);', src)
    assert call, "the load call of the share-corrections state"
    on_error = call.group(1)
    assert 'paint({ reason: "no_answer" })' in on_error
    assert "e.data.share_corrections" in on_error
