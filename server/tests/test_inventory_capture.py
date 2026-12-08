import io
import json
from pathlib import Path
import runpy
from urllib.parse import parse_qs, urlsplit

import pytest


def test_capture_checks_pagination_and_publishes_complete_json(tmp_path, monkeypatch):
    capture = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/capture-inventory.py"))["capture"]
    rows = [{"id": i, "archived": i == 101} for i in range(1, 102)]
    second = rows[100:]
    total = 101

    def get(url, timeout):
        parsed = urlsplit(url)
        query = parse_qs(parsed.query)
        assert query["sort"] == ["id:asc"] and query["limit"] == ["100"]
        if parsed.path == "/api/v1/spool":
            assert query["allow_archived"] == ["true"]
            first = query["offset"] == ["0"]
            page = rows[:100] if first else second
            count = 101 if first else total
        else:
            assert parsed.path in {"/api/v1/vendor", "/api/v1/filament"}
            page, count = [], 0
        response = io.BytesIO(json.dumps(page).encode())
        response.headers = {"x-total-count": str(count)}
        return response

    monkeypatch.setitem(capture.__globals__, "urlopen", get)
    destination = tmp_path / "snapshot.json"
    capture("http://localhost:7912", destination)
    assert json.loads(destination.read_bytes()) == {"vendors": [], "filaments": [], "spools": rows}
    with pytest.raises(FileExistsError):
        capture("http://localhost:7912", destination)
    other = tmp_path / "incomplete.json"
    for second, total in [([], 101), ([rows[0]], 101), (rows[100:], 102)]:
        with pytest.raises(ValueError):
            capture("http://localhost:7912", other)
        assert not other.exists()
