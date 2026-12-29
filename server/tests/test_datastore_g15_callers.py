"""Database-mode refusals at first-run, analytics and setup language callers."""
import asyncio
import json
from unittest.mock import Mock

import pytest
from starlette.requests import Request

from spoolwarden import address_cli, analytics, datastore_mode as dm, firstrun, languages
from spoolwarden.inventory_client import InventoryError
from spoolwarden.setup_page import shell_html


def test_completed_feature_change_still_shows_next_step(monkeypatch):
    refused = dm.DatastoreRefused("sealed_source", "/private/marker")
    mark = Mock(side_effect=refused)
    notes, lines = [], []
    monkeypatch.setattr(firstrun, "mark", mark)
    monkeypatch.setattr(address_cli, "reader_next", lambda *_: "install the reader")
    monkeypatch.setattr(address_cli.output, "note", notes.append)
    monkeypatch.setattr(address_cli.output, "out", lines.append)

    address_cli.after_features([], ["local_intake"], True)

    mark.assert_called_once_with("features")
    assert len(notes) == 1 and dm.REASONS[refused.reason] in notes[0] and refused.action in notes[0]
    assert refused.detail not in notes[0]
    assert len(lines) == 1 and "install the reader" in lines[0]


@pytest.mark.parametrize("native", [False, True])
def test_refused_cost_does_not_mark_inventory_down(monkeypatch, native):
    refused = dm.DatastoreRefused("migrating", mode=dm.MIGRATING)
    provider = Mock()
    monkeypatch.setattr(analytics, "inventory_provider", lambda _: provider)
    if native:
        provider.get_spool.side_effect = InventoryError("refused", status=503, body=dm.refusal_fields(refused))
    else:
        provider.get_spool.return_value = {"filament": {"material": "PLA"}}
        monkeypatch.setattr(analytics.usage_cost, "snapshot", Mock(side_effect=refused))
    state, cache = {}, {}

    with pytest.raises(dm.DatastoreRefused) as caught:
        analytics._spool_info(12, provider, cache, state)

    assert dm.refusal_fields(caught.value) == dm.refusal_fields(refused)
    assert not state and not cache


def test_strings_asset_refusal_carries_recovery_action(monkeypatch):
    refused = dm.DatastoreRefused("sealed_source", "/private/strings")
    monkeypatch.setattr(languages, "strings_js", Mock(side_effect=refused))
    request = Request({"type": "http", "path_params": {"name": "de.js"}})

    response = asyncio.run(shell_html.serve_strings_asset(request))

    assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
    body = json.loads(response.body)
    assert body == {"error": dm.REASONS[refused.reason], **dm.refusal_fields(refused)}
    assert refused.detail not in response.body.decode()
