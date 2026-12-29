"""A seal during a meter refresh must leave the owner record untouched."""
import os
from pathlib import Path

import pytest

from spoolwarden import analytics, config, datastore_mode, demo, enterprise, operational_state
from spoolwarden import printer_care as care, printer_observations


# writes its own datastore record; needs the fixed HOME mode
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(os.name == "nt", reason="Fixed HOME mode")]
PRINTER = "workshop"  # the printer whose records are written
NOW = 1700000000  # the pinned time, epoch seconds
HOURS = "00000000-0000-4000-8000-000000000071"  # id of the schedule counted in print hours
GRAMS = "00000000-0000-4000-8000-000000000072"  # id of the schedule counted in grams


@pytest.fixture
def stores(tmp_path, monkeypatch):
    root = tmp_path / "state"
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(root))
    assert config.paths().state == root
    record = tmp_path / datastore_mode.RECORD_NAME
    monkeypatch.setattr(datastore_mode, "record_path", lambda: record)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(enterprise, "is_enabled", lambda: False)
    record.write_bytes(datastore_mode.render(datastore_mode.Record(mode=datastore_mode.HOME)))
    datastore_mode.forget_cache()
    try:
        paths = {"O25": care._path(PRINTER), "O26": printer_observations._path(PRINTER)}
        assert all(path.is_relative_to(root) for path in paths.values())
        for ref, unit in ((HOURS, "hours"), (GRAMS, "grams")):
            care.apply(PRINTER, "fixture", "owner", {
                "id": ref, "action": "schedule", "unit": unit, "every": 10, "task": unit, "guidance": "card",
            }, now=NOW - 1000)
        state = care._read(PRINTER)
        state["usage_ids"] = {"A": NOW - 900}
        care.update_meter(state, "grams", 12, "usage", NOW - 900)
        state["schedules"][GRAMS]["baseline"] = 12
        operational_state.write(care._guarded_path(PRINTER), state)
        operational_state.write(printer_observations._guarded_path(PRINTER),
                                {"version": 1, "intervals": [], "busy_seconds": 7200})
        yield paths
    finally:
        datastore_mode.forget_cache()


@pytest.mark.parametrize("store", ["O25", "O26"])
@pytest.mark.parametrize("parent", [False, True], ids=["member", "parent"])
def test_seal_during_accounting_prevents_publication(stores, monkeypatch, store, parent):
    before = {key: path.read_bytes() for key, path in stores.items()}
    prior = care._read(PRINTER)
    target = stores[store]
    marker = datastore_mode.seal_path(target.parent if parent else target)
    if os.geteuid() == 0:
        pytest.skip("Replacement observer requires the unprivileged writer path")
    replacements = []
    replace = os.replace

    def track(src, dst, *args, **kwargs):
        result = replace(src, dst, *args, **kwargs)
        if Path(dst) in stores.values():
            replacements.append((Path(dst), marker.exists()))
        return result

    def collect(days, pid, *, source_ids):
        nonlocal seal_on_read
        assert (days, pid, source_ids) == (90, PRINTER, True)
        yield PRINTER, "fixture", {"id": "A", "grams": 12, "ended": NOW - 900}
        for _ in range(2):
            yield PRINTER, "fixture", {"id": "B", "grams": 8, "ended": NOW - 20}
        if seal_on_read:
            marker.write_text("sealed", encoding="utf-8")
            seal_on_read = False

    seal_on_read = True
    monkeypatch.setattr(os, "replace", track)
    monkeypatch.setattr(analytics, "_collect_entries", collect)
    with pytest.raises(datastore_mode.DatastoreRefused) as caught:
        care.refresh(PRINTER, NOW)
    assert caught.value.reason == "sealed_source" and caught.value.detail.startswith(store)
    assert marker.read_text(encoding="utf-8") == "sealed"
    assert not replacements
    assert {key: path.read_bytes() for key, path in stores.items()} == before

    marker.unlink()
    care.refresh(PRINTER, NOW)
    assert replacements == [(stores["O25"], False)]
    assert stores["O26"].read_bytes() == before["O26"]
    current = care._read(PRINTER)
    assert current["receipts"] == prior["receipts"]
    assert current["completions"] == prior["completions"]
    assert current["usage_ids"] == {"A": NOW - 900, "B": NOW - 20}
    assert current["schedules"][HOURS]["baseline"] == current["meters"]["hours"]["total"] == 2
    assert current["schedules"][GRAMS]["baseline"] == 12
    assert current["meters"]["grams"]["total"] == 20
