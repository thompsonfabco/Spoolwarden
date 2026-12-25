"""Monthly XML duplicates must count once per printer across usage reports."""

import csv
import io
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from spoolwarden import csv_io, datastore_mode as dm
from spoolwarden.bridge import registry, usage
from test_api_bridge2 import CODE, NAME, SERIAL, client, fk_env, mapper, mgr, sm  # noqa: F401


PEER = "0948AD222222222"  # serial of a second printer
PEER_NAME = "Second H2D"  # its name, as the reports show it
NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)  # the pinned time of the usage module
MONTH = NOW.strftime("%Y-%m")  # the month file that the seeded records go into


def _seed_month(serial, keys, undo=False):
    """Write only the monthly XML, with the same A identity on both printers."""
    folder = usage._dir(serial)
    path = folder / usage.DIR / f"{MONTH}.xml"
    records = {
        key: dict(id=key * 32, at=f"{MONTH}-12T12:00:0{i}Z", job=f"job-{key}",
                  grams=12.5, spool_id=2, slot="A1", observe=False)
        for i, key in enumerate("ab")
    }
    undone = [dict(entry="a" * 32, at=f"{MONTH}-13T00:00:00Z")] if undo else []
    usage._save(path, dict(entries=[records[key] for key in keys], undone=undone))
    assert not (folder / usage.FILE).exists()
    return path


def _usage_csv(serial=None):
    """CSV carries printer and job names rather than entry IDs."""
    text = csv_io.export_csv("usage", days=366, printer=serial)
    return list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))


def _check_reports(client, undo):
    """Check the same independently expected results before and after restart."""
    combined = _usage_csv()
    for serial, name, keys, ignored in ((SERIAL, NAME, "ba", undo), (PEER, PEER_NAME, "a", False)):
        url = f"/api/printers/{serial}/usage?days=366"
        detail = client.get(url)
        monthly = client.get(url + "&by=month")
        assert detail.status_code == 200, detail.text
        assert monthly.status_code == 200, monthly.text
        expected = [(key * 32, f"job-{key}", 12.5, ignored and key == "a") for key in keys]
        for rows in (usage.entries(serial, days=366), detail.json()["entries"]):
            assert [(row["id"], row["job"], row["grams"], row["undone"]) for row in rows] == expected
        prints = 1 if ignored else len(keys)
        grams = 12.5 * prints
        totals = [dict(month=MONTH, prints=prints, grams=grams, unfinished_prints=0)]
        assert usage.entries(serial, days=366, by="month")["months"] == totals
        assert monthly.json()["months"] == totals

        selected = _usage_csv(serial)
        assert selected == [row for row in combined if row["printer"] == name]
        assert [(row["job"], float(row["grams"]), row["undone"]) for row in selected] == [
            (f"job-{key}", 12.5, "yes" if ignored and key == "a" else "no") for key in keys
        ]
        assert sum(float(row["grams"]) for row in selected if row["undone"] == "no") == grams

    assert len(combined) == 3


def _reopen(mode, undo):
    """Use the inherited datastore test record and existing printer data without seeding."""
    from starlette.testclient import TestClient

    from spoolwarden import pairing
    from spoolwarden.api import create_app
    from spoolwarden.bridge import mapping
    from test_api_bridge2 import FakeManager, FakeSM

    if sys.platform == "win32" and mode == dm.LEGACY_SPLIT:
        # As in conftest, Windows normally has a fixed HOME state.
        dm._WINDOWS_STATE = dm._read_uncached(dm.record_path())
    assert dm.read_mode().mode == mode
    manager = FakeManager()
    inventory = FakeSM()
    app = create_app(inventory, printers=manager, mapper=mapping.Mapper(manager))
    paired = TestClient(app)
    paired.headers["Authorization"] = "Bearer " + pairing.redeem_code(pairing.issue().code)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(usage, "_now", NOW.timestamp)
        _check_reports(paired, undo)
    assert not inventory.used and not manager.writes


@pytest.mark.parametrize("mode", [
    dm.HOME,
    pytest.param(dm.LEGACY_SPLIT, marks=pytest.mark.datastore_legacy_split),
])
@pytest.mark.parametrize("undo", [False, True], ids=["aab", "aab-undo-a"])
def test_xml_only_usage_reports_count_each_id_once_per_printer(client, sm, mgr, mode, undo, monkeypatch):
    """AAB reports B then A, while the peer's A remains independently visible."""
    assert dm.read_mode().mode == mode
    monkeypatch.setattr(usage, "_now", NOW.timestamp)
    registry.upsert(registry.Printer(PEER, PEER_NAME, "O1D", "10.0.0.6", CODE, True, cert_fp="ef" * 32))
    paths = [_seed_month(SERIAL, "aab", undo), _seed_month(PEER, "a")]
    original = [path.read_bytes() for path in paths]
    _check_reports(client, undo)
    assert [path.read_bytes() for path in paths] == original
    assert not sm.used and not mgr.writes

    # Start in server/ so the datastore child hook and the package are both importable.
    code = (
        "import sys; sys.path.insert(0, 'tests'); "
        "from test_t02_usage_reports import _reopen; _reopen(sys.argv[1], sys.argv[2] == 'True')"
    )
    subprocess.run([sys.executable, "-c", code, mode, str(undo)],
                   cwd=Path(__file__).resolve().parents[1], check=True, timeout=30)
    assert [path.read_bytes() for path in paths] == original
