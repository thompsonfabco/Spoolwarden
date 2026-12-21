"""T06-1, AT06-1: every store that moves is registered exactly once. No database."""
from __future__ import annotations

import dataclasses
import os

import pytest

from spoolwarden.enterprise.store import import_registry as registry
from spoolwarden.import_adapters import core


def test_the_census_has_the_105_stores_that_move():
    codes = registry.census()
    assert len(codes) == len(set(codes)) == 105


def test_every_store_is_accounted_for_exactly_once():
    registry.check()


def test_a_removed_registration_is_refused():
    first = registry.ADAPTERS[0]
    with pytest.raises(registry.RegistryError, match=f"{first.codes[0]}: not registered"):
        registry.check(registry.ADAPTERS[1:])


def test_a_duplicated_registration_is_refused():
    first = registry.ADAPTERS[0]
    with pytest.raises(registry.RegistryError, match=f"{first.codes[0]}: registered 2 times"):
        registry.check((*registry.ADAPTERS, first))


def test_a_store_outside_the_census_is_refused():
    stray = dataclasses.replace(registry.ADAPTERS[0], codes=("Z99",), tables=())
    with pytest.raises(registry.RegistryError, match="Z99: not in the census"):
        registry.check((*registry.ADAPTERS, stray))


def test_the_abandon_list_has_no_control_table():
    control = {t for a in registry.ADAPTERS for t in a.control}
    assert not control & set(registry.import_tables())


def test_a_sink_takes_the_rows_one_at_a_time_and_the_digest_is_the_same():
    rows = [core.Row("t.a", (i,), {"id": i, "data": bytes([i]) * 1000}) for i in range(3)]
    adapter = core.Adapter(("Z99",), 1, ("t.a",), lambda _source: iter(rows))
    taken = []
    streamed = core.run(adapter, None, taken.append)
    kept = core.run(adapter, None)
    assert taken == rows and streamed.rows == [] and kept.rows == rows
    assert streamed.digest == kept.digest == core.digest(rows)
    assert core.digest(rows[:2]) != streamed.digest


def test_neither_the_result_nor_a_refusal_shows_a_stored_value():
    rows = [core.Row("t.a", ("host.example",), {"secret": "s3cr3t-value"})] * 2
    result = core.run(core.Adapter(("Z99",), 1, ("t.a",), lambda _source: iter(rows)), None)
    assert [r.place for r in result.refused] == ["t.a row 2"]
    shown = repr(result) + "".join(result.lines)
    assert "s3cr3t-value" not in shown and "host.example" not in repr(result.refused)


def test_every_place_of_the_inventory_identity_is_mapped():
    import hashlib
    digest = hashlib.sha256(b"old").hexdigest()
    row = core.Row("t.a", ("s", "old"), {"authority": "old", "hash": digest, "document": {"authority": "old", "n": 1}},
                   (("key.1", "id"), ("authority", "id"), ("hash", "sha256"), ("document.authority", "id")))
    got = core.remap(row, "old", "new")
    assert got.key == ("s", "new") and got.values == {
        "authority": "new", "hash": hashlib.sha256(b"new").hexdigest(), "document": {"authority": "new", "n": 1}}
    assert row.values["document"]["authority"] == "old" and core.remap(row, "other", "new") == row


def test_a_source_written_during_the_import_stops_it(tmp_path):
    source = core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory")
    source.state.mkdir()

    def writes(_source):
        (source.state / "late").write_text("x")
        yield core.Row("t.a", (1,), {"id": 1})

    with pytest.raises(core.SourceChanged), core.unchanged(source):
        core.run(core.Adapter(("Z99",), 1, ("t.a",), writes), source)


def test_a_change_that_keeps_size_and_time_is_seen(tmp_path):
    source = core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory",
                         tmp_path / "backups")
    source.state.mkdir()
    path = source.state / "a"
    path.write_text("x")
    info = path.stat()
    before = core.fingerprint(source)
    path.write_text("y")
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert core.fingerprint(source) != before
