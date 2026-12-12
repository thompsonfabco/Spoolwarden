"""RTA-X0110: tools/capture-inventory.py writes the field definitions and settings it was asked for."""
import io
import json
import runpy
from pathlib import Path

CAPTURE = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/capture-inventory.py"))["capture"]  # the tool's entry point


def _get(url, timeout):
    path = url.split("?")[0].split("localhost:7912")[1]
    if path.startswith("/api/v1/field/"):
        body, count = [{"key": "k_" + path.rsplit("/", 1)[1], "name": "K"}], 1
    elif path == "/api/v1/setting/":
        body, count = {"currency": {"is_set": True, "value": '"EUR"'}, "x": {"is_set": False, "value": "d"}}, 1
    else:
        body, count = [], 0
    response = io.BytesIO(json.dumps(body).encode())
    response.headers = {"x-total-count": str(count)}
    return response


def test_x0110_fields_and_settings_are_in_the_snapshot_when_asked(tmp_path, monkeypatch):
    monkeypatch.setitem(CAPTURE.__globals__, "urlopen", _get)
    dest = tmp_path / "snap.json"
    CAPTURE("http://localhost:7912", dest, with_fields=True, with_settings=True)
    snap = json.loads(dest.read_bytes())
    assert [d["entity_type"] for d in snap["fields"]] == ["vendor", "filament", "spool"]
    assert snap["settings"] == {"currency": '"EUR"'}


def test_x0110_without_the_flags_the_snapshot_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setitem(CAPTURE.__globals__, "urlopen", _get)
    dest = tmp_path / "snap.json"
    CAPTURE("http://localhost:7912", dest)
    assert json.loads(dest.read_bytes()) == {"vendors": [], "filaments": [], "spools": []}
