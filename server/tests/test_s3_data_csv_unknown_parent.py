"""A spools CSV naming a Bambu Studio parent the uploaded system presets do not have raised ProfileError out of
import_spools (an unhandled error). The preview now marks the rows with that parent and adds nothing; the commit is
a 400 CsvError that names the parent, as the add refuses it."""
import pytest

from spoolwarden import csv_io, inventory
from spoolwarden.profiles.errors import ProfileError

CSV = ("vendor,name,material,net,bambu_parent\n"
       "Acme,Black,PLA,1000,Made Up PLA @BBL X1C\n"
       "Acme,White,PLA,1000,\n")  # one row with an unknown parent, one without


@pytest.fixture()
def refusing_add(monkeypatch):
    def add(sm, items, rules, dry, actor):
        raise ProfileError(400, "unknown_parent", "'Made Up PLA @BBL X1C' is not a usable Bambu Studio system preset",
                           parent="Made Up PLA @BBL X1C")
    monkeypatch.setattr(inventory, "add_and_link", add)


def test_the_preview_marks_the_row_with_the_unknown_parent(refusing_add):
    out = csv_io.import_spools(object(), CSV, dry_run=True, rules={})
    assert out["add"] == 0
    bad, good = out["rows"]
    assert bad["ok"] is False and bad["problems"][0]["column"] == "bambu_parent"
    assert good["ok"] is True


def test_the_commit_is_a_bad_request_naming_the_parent(refusing_add):
    with pytest.raises(csv_io.CsvError) as e:
        csv_io.import_spools(object(), CSV, dry_run=False, rules={})
    assert e.value.status == 400 and e.value.code == "unknown_parent" and "Made Up PLA" in e.value.message
