"""docs/claims.json, the only source of what is said about a release (tools/claims.py holds its rules)."""
import copy
import importlib.util
import json
import os
from pathlib import Path

import pytest

import spoolwarden
from spoolwarden import demo

ROOT = Path(__file__).resolve().parents[2]  # the repository
_SPEC = importlib.util.spec_from_file_location("sw_claims_tool", ROOT / "tools" / "claims.py")  # the tool under test
claims = importlib.util.module_from_spec(_SPEC)  # the tool, loaded from its file
_SPEC.loader.exec_module(claims)
DATA = json.loads(claims.CLAIMS.read_text(encoding="utf-8"))  # the list as committed
RELEASES = sorted({row["checked_for"] for row in DATA["claims"]}, key=claims.version)  # releases rows were read for


def test_the_list_is_well_formed():
    assert claims.shape(DATA) == []


@pytest.mark.parametrize("release", RELEASES)
def test_proofs_hold_in_the_release_the_row_was_read_for(release):
    tag = "v" + release
    rows = [row for row in DATA["claims"] if row["checked_for"] == release]
    if not claims.has_ref(ROOT, tag):
        if claims.version(release) >= claims.version(spoolwarden.__version__):  # the coming release: the files here
            assert claims.proofs(rows, None) == []
            return
        if os.environ.get("SW_CLAIMS_REQUIRE_HISTORY") == "1":
            pytest.fail(f"no history for {tag}")
        pytest.skip(f"no history for {tag}")
    assert claims.proofs(rows, tag) == []


def test_the_hubs_own_places_say_what_the_rows_say():
    assert claims.places(claims.rows_for(DATA, spoolwarden.__version__)) == []


def test_sample_data_row_agrees_with_the_demo_lock_of_this_version():
    row, = (row for row in claims.rows_for(DATA, spoolwarden.__version__) if row["id"] == "sample-data")
    assert demo.MOUNTABLE is (row["state"] == "released")


@pytest.mark.parametrize("change", [{"proof": []}, {"proof": [{"file": "README.md", "hsa": "text"}]},
                                    {"proof": [{"has": "text"}]}, {"places": [{"repo": "hub", "file": "a", "lack": "b"}]}])
def test_a_row_that_proves_nothing_is_refused(change):
    data = copy.deepcopy(DATA)
    data["claims"][0].update(change)
    assert claims.shape(data)


def test_versions_compare_as_numbers():
    assert claims.version("0.10.0") > claims.version("0.9.0")


def test_two_rows_for_one_release_are_refused():
    data = copy.deepcopy(DATA)
    data["claims"].append(dict(data["claims"][0], **{"from": "0.9.0"}))
    assert claims.shape(data) == [f"{data['claims'][0]['id']}: two rows are true for 0.9.0"]


def test_a_row_not_read_for_the_release_is_refused():
    wrong, _ = claims.check(DATA, "0.9.0")
    assert any("checked for 0.8.2, not for 0.9.0" in line for line in wrong)


def test_a_proof_that_no_longer_holds_is_named():
    row = copy.deepcopy(DATA["claims"][0])
    row["proof"] = [{"file": "README.md", "has": "no such text in the file"}]
    assert claims.proofs([row], None)


def test_without_history_the_check_is_skipped_never_passed(tmp_path):
    wrong, skipped = claims.check(DATA, "0.8.2", "HEAD", root=tmp_path)
    rows = claims.rows_for(DATA, "0.8.2")
    assert not wrong and len(skipped) == len(rows)
    wrong, _ = claims.check(DATA, "0.8.2", "HEAD", require_history=True, root=tmp_path)
    assert len(wrong) == len(rows)
