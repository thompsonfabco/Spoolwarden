"""RTA-X0228: a spool the inventory does not have and a Recently added record the Hub does not have are answered with
plain sentences (the code stays `not_found`), not with the inventory's raw transport line."""
from __future__ import annotations

import io
import json
import urllib.error
import urllib.request

import pytest

from spoolwarden import demo, intake_history
from spoolwarden.api import middleware
from spoolwarden.cli import intake_recent
from spoolwarden.inventory_client import InventoryClient, InventoryError


def _missing_spool(monkeypatch, detail):
    """Turn a transport 404 into the real inventory client's error."""
    def urlopen(request, *, timeout):
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(detail))

    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(InventoryError) as caught:
        InventoryClient("http://inventory.test").get("spool/999")
    return caught.value


def test_x0228_a_missing_spool_is_named_plainly(monkeypatch):
    exc = _missing_spool(monkeypatch, b'{"message": "No spool with ID 999 found."}')
    body = json.loads(middleware._to_response(exc).body)
    assert body["error"] == "not_found"
    assert body["message"] == "Spool 999 is not in the inventory."


def test_x0228_the_raw_transport_line_is_never_shown(monkeypatch):
    exc = _missing_spool(monkeypatch, b"not json")
    body = json.loads(middleware._to_response(exc).body)
    assert body["error"] == "not_found" and body["message"] == "Not found in the inventory."
    assert str(exc) not in body["message"] and "GET" not in body["message"]


@pytest.mark.parametrize("rid", ["<script>", "0123456789ab"])
def test_x0228_a_missing_intake_record_is_named_plainly(tmp_path, monkeypatch, rid):
    monkeypatch.setattr(intake_history, "_root", lambda: tmp_path)
    with pytest.raises(intake_history.HistoryError) as got:
        intake_history.get(rid)
    assert got.value.code == "not_found" and got.value.status == 404
    assert str(got.value) == "That record is not in Recently added. Only the newest additions are kept."


def test_x0228_the_cli_still_names_the_id_it_was_given(monkeypatch, capsys):
    monkeypatch.setattr(intake_history, "keep", lambda: 20)
    err = intake_history.HistoryError(404, "not_found", intake_history.NO_RECORD)
    assert intake_recent._history_error(err, "abc") != 0
    said = capsys.readouterr()
    assert '"abc" is not a record in Recently added' in said.out + said.err
