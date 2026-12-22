"""T06-1: the import adapters of the payload stores. No database."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from spoolwarden import library
from spoolwarden.import_adapters import core, payload
from spoolwarden.profiles import statexml

LIVE, BUILDS, LIBRARY, ARTIFACTS, UPLOADS = payload.ADAPTERS  # one adapter per source, in the exported order
STAMP = "20260102-030405"  # a build stamp
ENTRY = "library/acme/basic-pla.json"  # a library entry's path


@pytest.fixture
def source(tmp_path, monkeypatch) -> core.Source:
    for name, folder in (("ETC", "etc"), ("STATE", "state"), ("WEB_STATE", "web")):
        (tmp_path / folder).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name}", str(tmp_path / folder))
    return core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory")


def _tree(source: core.Source) -> dict:
    """Every file under the source with its content digest and time."""
    root = source.etc.parent
    return {str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in sorted(root.rglob("*")) if p.is_file()}


def _run(adapter: core.Adapter, source: core.Source) -> core.Result:
    """Two runs, which must agree and leave the source as it was."""
    before = _tree(source)
    first, second = core.run(adapter, source), core.run(adapter, source)
    assert first.digest == second.digest and first.refused == second.refused
    assert _tree(source) == before
    return first


def _rows(result: core.Result, table: str) -> list[dict]:
    return [row.values for row in result.rows if row.table == table]


def _reasons(result: core.Result) -> list[tuple[str, str, str]]:
    return [(r.code, r.place, r.reason) for r in result.refused]


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_every_adapter_yields_nothing_without_a_source(source):
    for adapter in payload.ADAPTERS:
        result = _run(adapter, source)
        assert result.rows == [] and result.refused == []


def test_every_code_is_covered():
    codes = [code for adapter in payload.ADAPTERS for code in adapter.codes]
    assert codes == ["C02", "C04", "M18", "C10", "C09", "O40", "O41a"]


def test_live_files_and_meta(source):
    live = source.state / "profiles" / "live"
    preset = _write(live / "user" / "filament" / "one.json", b'{"name": "one"}')
    _write(live / "system" / "base.json", b"{}")
    _write(live / "orca" / "user" / "two.json", b"{}")
    _write(live / "user" / "big.json", b"x" * ((4 << 20) + 1))
    _write(live / "stray.txt", b"x")
    statexml.write(live / "meta.json", {"owner": "device-one", "live_at": 1.5})
    result = _run(LIVE, source)
    assert [(r["tree"], r["rel_path"]) for r in _rows(result, "profiles.live_file")] == [
        ("user", "filament/one.json"), ("orca/user", "two.json")]
    system, = _rows(result, "profiles.live_system_file")
    assert system == {"rel_path": "base.json", "content": b"{}", "sha256": hashlib.sha256(b"{}").hexdigest()}
    meta, = _rows(result, "profiles.live_meta")
    assert meta["body"] == {"owner": "device-one", "live_at": 1.5} and meta["updated_at"].tzinfo is not None
    assert _reasons(result) == [("C02", "live/stray.txt", payload._STRAY),
                                ("C02", "live/user/big.json", "too large")]
    preset.write_bytes(b'{"name": "changed"}')
    assert _run(LIVE, source).digest != result.digest


def test_builds_and_held_copies(source):
    builds = source.state / "profiles" / "builds"
    build = builds / STAMP
    build.mkdir(parents=True)
    statexml.write_plain(build / "BUILD.json", {"presets": [], "stamp": STAMP})
    statexml.write_plain(build / "SLICER.json", {"base": {"one": {"status": "new"}}}, also_json=True)
    preset = _write(build / "base" / "one.json", b"{}")
    _write(build / "exports" / "target" / "one.json", b"{}")
    _write(build / "held" / "base" / "one.json", b'{"held": 1}')
    _write(build / "held" / "stray.json", b"{}")
    _write(build / "other" / "x.json", b"{}")
    _write(builds / "20260101-000000" / "base" / "lost.json", b"{}")
    _write(builds / "20260101-000000" / "held" / "base" / "lost.json", b"{}")
    _write(builds / f"{STAMP}-2.tmp" / "x", b"x")
    result = _run(BUILDS, source)
    row, = _rows(result, "profiles.build")
    assert (row["stamp"], row["slicer"], row["has_orca"]) == (STAMP, {"base": {"one": {"status": "new"}}}, False)
    assert row["manifest"] == {"presets": [], "stamp": STAMP}
    files = {(r["tree"], r["name"]) for r in _rows(result, "profiles.build_file")}
    assert {("base", "one.json"), ("exports", "target/one.json"), ("", "BUILD.xml")} <= files
    held, = _rows(result, "profiles.build_held")
    assert (held["stamp"], held["tree"], held["name"], held["content"]) == (STAMP, "base", "one.json", b'{"held": 1}')
    assert sorted(_reasons(result)) == sorted([
        ("C04", "builds/20260101-000000", payload._NO_MANIFEST),
        ("C04", "builds/20260101-000000/base/lost.json", payload._NO_BUILD),
        ("M18", "builds/20260101-000000/held/base/lost.json", payload._NO_BUILD),
        ("M18", f"builds/{STAMP}/held/stray.json", payload._STRAY),
        ("C04", f"builds/{STAMP}/other/x.json", payload._STRAY),
        ("C04", f"builds/{STAMP}-2.tmp", payload._STRAY),
    ])
    preset.write_bytes(b'{"a": 1}')
    assert _run(BUILDS, source).digest != result.digest


def _adopt(tmp_path: Path) -> None:
    """One library version installed by the program's own writer."""
    entry = {"schema_version": 1, "vendor": "Acme", "product": "Basic PLA", "material": "PLA", "colors": [],
             "fields": {}, "published_ranges": {}, "conflicts": [], "source_quality": "official_tds",
             "sources": ["https://example.com/sheet"], "updated": "2026-01-02"}
    data = library.dumps(entry).encode("utf-8")
    _write(tmp_path / "download" / ENTRY, data)
    index = {"schema_version": 1, "library_version": 3, "count": 1,
             "entries": [{"path": ENTRY, "sha256": hashlib.sha256(data).hexdigest()}]}
    _write(tmp_path / "download" / "index.json", json.dumps(index).encode("utf-8"))
    assert library.adopt(tmp_path / "download") == 3


def test_library_versions_and_records(source, tmp_path, no_library):
    _adopt(tmp_path)
    result = _run(LIBRARY, source)
    version, = _rows(result, "profiles.library_version")
    assert version["library_version"] == 3
    entry, = _rows(result, "profiles.library_entry")
    assert (entry["dir"], entry["path"]) == (version["dir"], ENTRY)
    records = {r["name"]: r["body"] for r in _rows(result, "profiles.library_control")}
    current = records["current"]
    assert (current["dir"], current["version"]) == (version["dir"], 3)
    assert current["index_sha256"] == hashlib.sha256(version["index_doc"]).hexdigest()
    assert result.refused == []

    stored = source.state / "library" / "versions" / version["dir"]
    (stored / ENTRY).write_bytes(b"{}")
    changed = _run(LIBRARY, source)
    assert changed.digest != result.digest
    assert _reasons(changed) == [("C10", f"versions/{version['dir']}/{ENTRY}", payload._WRONG_SUM)]

    (stored / "index.json").write_bytes(b"not json")
    broken = _run(LIBRARY, source)
    assert _rows(broken, "profiles.library_version") == []
    assert ("C09", "current", payload._NO_VERSION) in _reasons(broken)


def test_artifacts_are_chunked(source):
    folder = source.state / "production" / "artifacts"
    data = b"a" * (1024 * 1024) + b"tail"
    digest = hashlib.sha256(data).hexdigest()
    _write(folder / digest, data)
    _write(folder / ("0" * 64), b"other bytes")
    _write(folder / ("1" * 64), b"")
    _write(folder / "note.txt", b"x")
    result = _run(ARTIFACTS, source)
    blob, = _rows(result, "production.artifact_blob")
    assert blob == {"digest": digest, "byte_length": len(data), "chunk_count": 2}
    chunks = _rows(result, "production.artifact_chunk")
    assert [c["seq"] for c in chunks] == [0, 1] and b"".join(c["data"] for c in chunks) == data
    assert chunks[1]["chunk_sha256"] == hashlib.sha256(b"tail").hexdigest()
    assert _reasons(result) == [("O40", "artifacts/" + "0" * 64, payload._WRONG_SUM),
                                ("O40", "artifacts/" + "1" * 64, payload._EMPTY),
                                ("O40", "artifacts/note.txt", payload._STRAY)]
    other = b"second artifact"
    _write(folder / hashlib.sha256(other).hexdigest(), other)
    assert _run(ARTIFACTS, source).digest != result.digest


def test_an_unfinished_upload_is_reported_and_gives_no_row(tmp_path):
    source = core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory")
    folder = source.state / "production" / "quarantine"
    folder.mkdir(parents=True)
    (folder / "0b0e0e5e-0000-4000-8000-000000000001").write_bytes(b"G1")
    result = core.run(UPLOADS, source)
    assert result.rows == [] and [r.code for r in result.refused] == ["O41a"]
