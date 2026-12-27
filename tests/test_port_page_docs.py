"""The printer port answers a browser with a short page; no document says it is not a web page."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # the repository


def test_no_document_denies_the_page_at_the_printer_port():
    for name in ("README.md", "docs/install-server.md", "docs/user-guide.md", "docs/update-from-spoolman.md"):
        text = " ".join((ROOT / name).read_text(encoding="utf-8").split())
        assert "not a web page" not in text, name
        assert "one short page with the way to the Hub" in text, name
