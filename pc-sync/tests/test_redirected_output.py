"""Output sent to a pipe or a file keeps names in other scripts."""
from __future__ import annotations

import io
import sys

from sw_sync import __main__ as cli


def test_piped_output_keeps_cyrillic(monkeypatch, tmp_path):
    raw = io.BytesIO()
    piped = io.TextIOWrapper(raw, encoding="cp1252", newline="\n")
    monkeypatch.setattr(sys, "stdout", piped)
    monkeypatch.setattr(sys, "__stdout__", piped)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.setattr(cli, "_dispatch", lambda *args: cli._out("Катушка") or 0)
    assert cli.main(["--appdata", str(tmp_path / "a"), "--localappdata", str(tmp_path / "l"), "status"]) == 0
    assert raw.getvalue().decode("utf-8") == "Катушка\n"
