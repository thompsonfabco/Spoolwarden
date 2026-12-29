"""The downloaded Filament Catalog in ENTERPRISE_PG (tables profiles.library_*)."""
from __future__ import annotations

import hashlib
import io
import json
import urllib.error
from pathlib import Path

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import library, moved_store

URL = "http://127.0.0.1:9/"                             # the folder URL the fake opener answers
PATH = "library/sunlu/pla-plus-2-0.json"                # the one entry of every published version
PACKAGED = Path(library.__file__).parent / "library_data"  # the empty bundled index (version 0)


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(library, "BUNDLED", PACKAGED)
    monkeypatch.setattr(library, "_load_cache", None)
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))


def published(version: int, colour: str, products: tuple = ()):
    """An opener that serves one library version, with a further entry for each of `products`."""
    entry = {"schema_version": 1, "vendor": "SUNLU", "product": "PLA+ 2.0", "material": "PLA", "colors": [colour],
             "bambu_parent": "Bambu PLA Tough+",
             "fields": {"nozzle_temperature_range_low": ["205"], "nozzle_temperature_range_high": ["245"]},
             "published_ranges": {"bed_all_plates": "50-60"}, "conflicts": [], "source_quality": "official_page",
             "sources": ["https://www.sunlu.com/x"], "updated": "2026-11-01"}
    raw = json.dumps(entry).encode("utf-8")
    index = {"schema_version": 1, "library_version": version, "count": 1, "entries": [
        {"vendor": "SUNLU", "product": "PLA+ 2.0", "material": "PLA", "path": PATH,
         "sha256": hashlib.sha256(raw).hexdigest(), "updated": "2026-11-01"}]}
    files = {URL + PATH: raw}
    for product in products:
        other = json.dumps({**entry, "product": product}).encode("utf-8")
        path = library.rel_path({**entry, "product": product})      # the only place an update accepts it
        index["entries"].append({**index["entries"][0], "product": product, "path": path,
                                 "sha256": hashlib.sha256(other).hexdigest()})
        files[URL + path] = other
    index["count"] = len(index["entries"])
    files[URL + "index.json"] = json.dumps(index).encode("utf-8")

    def opener(request, timeout=None):
        if request.full_url not in files:
            raise urllib.error.HTTPError(request.full_url, 404, "not found", {}, None)
        return io.BytesIO(files[request.full_url])

    return opener


def install(version: int, colour: str):
    return library.update(URL, opener=published(version, colour))


def colours() -> list:
    return library.load().lookup("SUNLU", "PLA+ 2.0").library["colors"]


def stored_versions() -> list:
    with moved_store.read() as tx:
        tx.cur.execute("SELECT library_version FROM profiles.library_version ORDER BY library_version")
        return [row[0] for row in tx.cur.fetchall()]


def test_pg_update_prune_and_rollback_round_trip(moved_pg, tmp_path):
    assert library.load().source == "none"
    for version, colour in ((1, "Red"), (2, "Blue"), (3, "Green")):
        result = install(version, colour)
        assert result.changed and result.error is None
        assert library.load().version == version and colours() == [colour]
    assert stored_versions() == [2, 3]
    assert library.last_check()["ok"] is True
    assert library.rollback() == 2
    assert colours() == ["Blue"] and library.rolled_back_from() == 3
    assert not (tmp_path / "state" / "library").exists()


def test_pg_adopt_installs_into_the_database(moved_pg, tmp_path):
    src = tmp_path / "old"
    opener = published(4, "Red")
    for name in ("index.json", PATH):
        dest = src / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        with opener(type("Request", (), {"full_url": URL + name})) as response:
            dest.write_bytes(response.read())
    assert library.adopt(src) == 4
    assert library.load().source == "updated" and colours() == ["Red"]
    assert library.adopt(src) is None


def test_pg_a_damaged_entry_is_never_served(moved_pg, caplog):
    """D469: it is left out and named in the log, as in file mode; the others stay."""
    assert library.update(URL, opener=published(1, "Red", ("PETG Other",))).changed
    with moved_store.write() as tx:
        tx.cur.execute("UPDATE profiles.library_entry SET content = %s WHERE path = %s", (b"{}", PATH))
    found = library.load()
    damaged = found.lookup("SUNLU", "PLA+ 2.0")
    assert damaged is None or damaged.library is None
    assert found.lookup("SUNLU", "PETG Other").library["colors"] == ["Red"]
    assert any(PATH in record.getMessage() for record in caplog.records)
    with pytest.raises(library.LibraryError, match="damaged"):     # asked for by itself it says why
        library._stored_entry(found.root.name, PATH, hashlib.sha256(b"other").hexdigest())


def test_pg_a_damaged_index_is_never_served(moved_pg):
    install(1, "Red")
    with moved_store.write() as tx:
        tx.cur.execute("UPDATE profiles.library_version SET index_doc = %s", (b"{}",))
    with pytest.raises(library.LibraryError, match="damaged"):
        library.load()


def test_pg_an_interrupted_update_leaves_the_old_version_current(moved_pg, monkeypatch):
    install(1, "Red")

    def stop(keep, tx=None):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(library, "_prune", stop)    # after the new rows and pointers, before the commit
    result = install(2, "Blue")
    assert not result.changed and result.error
    assert library.load().version == 1 and colours() == ["Red"]
    assert stored_versions() == [1]
    assert library.last_check()["ok"] is False


def test_an_unreachable_database_is_never_an_empty_library(moved_unreachable, tmp_path):
    (tmp_path / "old").mkdir()
    for call in (library.load, library.rollback, library.rolled_back_from, library.last_check,
                 lambda: library.due({}, 0.0), lambda: install(1, "Red")):
        with pytest.raises(moved_store.Unreachable):
            call()
