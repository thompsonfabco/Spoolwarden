"""Check storage imports and library planning through their public error handlers."""
import json
from unittest.mock import Mock

import pytest

from spoolwarden import apply, cli, config, datastore_mode as dm, inventory, library, modules, output, storage
from spoolwarden.inventory_client import InventoryError
from test_setup_page import CODE, H, app, client, env, helper, manager  # noqa: F401


def _check_refusal(reply):
    assert reply["code"] == dm.REFUSAL_CODE
    assert reply["reason"] == "sealed_source"
    assert reply["action"] == dm.ACTIONS["sealed_source"]
    assert "/private/store" not in json.dumps(reply)


@pytest.mark.parametrize("dry", ["1", "0"])
def test_setup_location_import_preserves_native_refusal(app, monkeypatch, dry):
    refusal = dm.DatastoreRefused("sealed_source", "/private/store", mode=dm.HOME)
    read = Mock(side_effect=InventoryError("/private/store", 503, dm.refusal_fields(refusal)))
    monkeypatch.setattr(inventory, "_used_locations", read)
    before = storage.current().locations
    response = client(app).post(f"/setup/api/import/locations?dry_run={dry}", content=b"name\nTest shelf\n",
                                headers={**H, "X-Setup-Code": CODE})
    read.assert_called_once()
    assert response.status_code == 503
    _check_refusal(response.json())
    assert storage.current().locations == before


@pytest.mark.parametrize("caller", ["cli", "helper"])
def test_library_refusal_stops_planning_before_changes(env, helper, monkeypatch, capsys, caller):
    cfg = config.load()
    cfg["modules"]["library"] = caller == "cli"
    config.save(cfg)
    before = config.load()
    assert ("library" in modules.enabled(before)) == (caller == "cli")
    probe = Mock(side_effect=dm.DatastoreRefused("sealed_source", "/private/store", mode=dm.HOME))
    monkeypatch.setattr(library, "load", probe)
    monkeypatch.setattr(apply, "execute", lambda *a, **kw: pytest.fail("a refused plan reached execution"))
    if caller == "cli":
        monkeypatch.setattr(cli.context, "_require_root", lambda: True)
        capsys.readouterr()
        assert cli.main(["--json", "modules", "apply"]) == output.FAILED
        reply = json.loads(capsys.readouterr().out)
    else:
        reply = helper({"op": "module", "code": CODE, "name": "library", "on": True})
        assert reply["status"] == 503
    assert not reply["ok"]
    _check_refusal(reply)
    probe.assert_called_once()
    assert config.load() == before and not env
