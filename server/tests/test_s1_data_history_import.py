"""The Hub page's CSV import answers a failed or half-done add with its own reason, not a bare 500 (RTA-X0078)."""
import pytest

from spoolwarden import csv_io, inventory
from spoolwarden.inventory.spoolman_client import AddResult
from spoolwarden.profiles.errors import ProfileError
from spoolwarden.spoolman import SpoolmanError

from test_setup_page import CODE, H, app, client, env, helper, manager  # noqa: F401


def _import(c):
    return c.post("/setup/api/import/spools?dry_run=0", content=b"x\n", headers={**H, "X-Setup-Code": CODE})


def _raises(exc):
    def fail(*a, **kw):
        raise exc
    return fail


def test_a_half_done_add_names_the_spools_that_exist(app, helper, monkeypatch):
    monkeypatch.setattr(csv_io, "import_spools",
                        _raises(inventory.AddFailed("spoolman failed part-way: down", AddResult(spool_ids=[7, 8]))))
    r = _import(client(app))
    assert r.status_code == 502
    assert r.json()["partial_spool_ids"] == [7, 8] and "part-way" in r.json()["error"]


def test_a_profile_refusal_keeps_its_status_and_code(app, helper, monkeypatch):
    monkeypatch.setattr(csv_io, "import_spools", _raises(ProfileError(422, "bad_parent", "no such parent")))
    r = _import(client(app))
    assert r.status_code == 422 and r.json()["error"] == "no such parent" and r.json()["code"] == "bad_parent"


@pytest.mark.parametrize("status,expected", [(None, 503), (404, 404), (500, 502)])
def test_an_inventory_error_is_not_a_bare_500(app, helper, monkeypatch, status, expected):
    monkeypatch.setattr(csv_io, "import_spools", _raises(SpoolmanError("inventory said no", status)))
    r = _import(client(app))
    assert r.status_code == expected
