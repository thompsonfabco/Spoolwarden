"""Two rules of the bound restore on a real PostgreSQL (T08-3): a device the backup holds as claimed and the live Hub
never claimed stays unclaimed, and a live device time that Python cannot read refuses the restore by the device's
name. The stand-ins are those of the T08-2 rules file."""
from __future__ import annotations

import os

import pytest

from test_w01_t08_2_rules_pg import _backup_holds, _refused, _UNCLAIMED, hub  # noqa: F401  (fixture)

pytestmark = [pytest.mark.datastore_record,     # the epg fixture binds a record of its own
              pytest.mark.skipif(os.name == "nt", reason="needs os.geteuid: the Hub fixture names the test account as the trusted owner")]

# the station's device as the backup holds it: paired and claimed, its window another one than the live one
_CLAIMED = ("UPDATE devices.paired_device SET paired_at = now() - interval '9 days', "
            "claimed_at = now() - interval '9 days', expires_at = now() + interval '30 days' "
            "WHERE device_id = 'station'")
# the pairing link's three columns, and the digest its token is checked against
_LINK = "SELECT token_hash, paired_at, claimed_at, expires_at FROM devices.paired_device WHERE device_id = 'station'"


@pytest.mark.parametrize("window", ["- interval '1 hour'", "+ interval '1 hour'"], ids=["expired", "open"])
def test_a_claim_only_the_backup_holds_does_not_come_back(hub, monkeypatch, window):
    _backup_holds(monkeypatch, hub, _CLAIMED)
    hub.run(_UNCLAIMED.replace("- interval '1 hour'", window))
    live = hub.read(_LINK)
    assert live[0][1:3] == (None, None)
    hub.start()
    assert hub.read(_LINK) == live


@pytest.mark.parametrize("value", ["infinity", "-infinity", "20000-01-01 00:00:00+00", "0044-03-15 00:00:00+00 BC"])
@pytest.mark.parametrize("column", ["paired_at", "claimed_at", "expires_at"])
def test_a_live_time_that_cannot_be_read_refuses_by_the_device(hub, column, value):
    hub.run(f"UPDATE devices.paired_device SET {column} = '{value}' WHERE device_id = 'station'")
    assert "station" in _refused(hub, "devices")
