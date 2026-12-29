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


def test_every_document_has_a_row_or_is_listed_as_no_claim():
    found = claims.documents(ROOT)
    assert "docs/user-guide.md" in found
    assert claims.coverage(DATA, found) == []


@pytest.mark.parametrize("extra, said", [("a-new-folder/README.md", "no row names it"),
                                         ("docs/a-new-guide.md", "no row names it")])
def test_a_new_document_is_named(tmp_path, extra, said):
    (tmp_path / extra).parent.mkdir(parents=True)
    (tmp_path / extra).write_text("# New\n", encoding="utf-8")
    assert any(line.startswith(extra) and said in line for line in claims.coverage(DATA, claims.documents(tmp_path)))


@pytest.mark.parametrize("entry, said", [("docs/no-such-record.md", "no such document"),
                                         ("docs/user-guide.md", "a row's place and listed in no_claim")])
def test_a_wrong_no_claim_entry_is_named(entry, said):
    data = copy.deepcopy(DATA)
    data["no_claim"].append({"file": entry, "reason": "forged"})
    assert any(said in line and entry in line for line in claims.coverage(data, claims.documents(ROOT)))


@pytest.mark.parametrize("fault", ["place", "document"])
def test_the_release_check_looks_at_places_and_documents(tmp_path, monkeypatch, capsys, fault):
    data = copy.deepcopy(DATA)
    if fault == "place":
        next(row for row in data["claims"] if not row["until"])["places"] = [{"repo": "hub", "file": "docs/user-guide.md", "heading": "No such heading"}]
    else:
        data["no_claim"].append({"file": "docs/no-such-record.md", "reason": "forged"})
    (tmp_path / "claims.json").write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(claims, "CLAIMS", tmp_path / "claims.json")
    assert claims.main(["check", "--release", RELEASES[-1]]) == 1
    assert ("No such heading" if fault == "place" else "no-such-record") in capsys.readouterr().out


@pytest.mark.parametrize("place", [{"file": "docs/no-such-guide.md", "heading": "Alerts"},
                                   {"file": "docs/user-guide.md", "heading": "No such heading"},
                                   {"file": "docs/user-guide.md", "has": "no such text in the guide"}])
def test_a_wrong_place_is_named(place):
    row = copy.deepcopy(DATA["claims"][0])
    row["places"] = [dict(place, repo="hub")]
    assert claims.places([row])


def test_a_comment_in_a_code_block_is_no_heading():
    assert claims.headings("# Title\n```\n# not one\n```\n## Next\n") == {"Title", "Next"}


def test_sample_data_row_agrees_with_the_demo_lock_of_this_version():
    row, = (row for row in claims.rows_for(DATA, spoolwarden.__version__) if row["id"] == "sample-data")
    assert demo.MOUNTABLE is (row["state"] == "released")


@pytest.mark.parametrize("change", [{"proof": []}, {"proof": [{"file": "README.md", "hsa": "text"}]},
                                    {"proof": [{"has": "text"}]}, {"places": [{"repo": "hub", "file": "a", "lack": "b"}]},
                                    {"places": [{"repo": "hub", "file": "a"}]},
                                    {"places": [{"repo": "hbu", "file": "a", "heading": "b"}]},
                                    {"places": [{"repo": "hub", "file": "a", "has": ""}]},
                                    {"proof": [{"file": "README.md", "has": ""}]}])
def test_a_row_that_proves_nothing_is_refused(change):
    data = copy.deepcopy(DATA)
    data["claims"][0].update(change)
    assert claims.shape(data)


def test_versions_compare_as_numbers():
    assert claims.version("0.10.0") > claims.version("0.9.0")


def test_two_rows_for_one_release_are_refused():
    data = copy.deepcopy(DATA)
    row = next(row for row in data["claims"] if not row["until"])  # an ended row would not overlap
    data["claims"].append(dict(row, **{"from": "0.9.0"}))
    assert claims.shape(data) == [f"{row['id']}: two rows are true for 0.9.0"]


def test_a_row_not_read_for_the_release_is_refused():
    data = copy.deepcopy(DATA)
    next(row for row in data["claims"] if not row["until"])["checked_for"] = "0.8.2"
    wrong, _ = claims.check(data, "0.9.0")
    assert any("checked for 0.8.2, not for 0.9.0" in line for line in wrong)


def test_a_proof_that_no_longer_holds_is_named():
    row = copy.deepcopy(DATA["claims"][0])
    row["proof"] = [{"file": "README.md", "has": "no such text in the file"}]
    assert claims.proofs([row], None)


def test_without_history_the_check_is_skipped_never_passed(tmp_path):
    wrong, skipped = claims.check(DATA, RELEASES[-1], "HEAD", root=tmp_path)
    rows = claims.rows_for(DATA, RELEASES[-1])
    assert not wrong and len(skipped) == len(rows)
    wrong, _ = claims.check(DATA, RELEASES[-1], "HEAD", require_history=True, root=tmp_path)
    assert len(wrong) == len(rows)
