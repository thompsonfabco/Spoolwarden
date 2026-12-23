import hashlib
import io
import zipfile

import pytest

from sw_sync import zips
from sw_sync.treehash import left_out, left_out_for, preset_files, tree_hash

FILES = {"a.json": b"{}", "base/b.info": b"x", "c.txt": b"y"}
# sha256 of the contract formula over {"a.json": b"{}", "base/b.info": b"x"} (c.txt is not .json/.info)
FIXED_VECTOR = "d4b6cceb14a5ca9c7aa614bd8c3aa58962ce081d8e8230bdd1c40bacee8af6ed"


def _formula(entries: dict[str, bytes]) -> str:
    """The contract formula, written out inline (global constraints, 'Tree hash')."""
    h = hashlib.sha256()
    for path in sorted(entries):
        h.update(path.encode("utf-8") + b"\0" + hashlib.sha256(entries[path]).digest())
    return h.hexdigest()


def _write(root, files):
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


def test_tree_hash_contract(tmp_path):
    root = tmp_path / "tree"
    _write(root, FILES)
    expected = _formula({"a.json": b"{}", "base/b.info": b"x"})
    assert tree_hash(root) == expected
    # fixed vector, a literal, so a change to the formula on either side shows up (the server pins the same value)
    assert expected == FIXED_VECTOR
    assert tree_hash(root) == FIXED_VECTOR
    assert tree_hash(tmp_path / "missing") == hashlib.sha256(b"").hexdigest()


def test_tree_hash_suffix_casefold_and_sorting(tmp_path):
    root = tmp_path / "tree"
    _write(root, {"Z.JSON": b"1", "a b@x.Info": b"2", "base/y.json": b"3", "base/notes.txt": b"4",
                  "base/sub/q.json": b"5"})
    # "Z.JSON" < "a b@x.Info" < "base/..." as plain string order (uppercase first)
    assert tree_hash(root) == _formula({"Z.JSON": b"1", "a b@x.Info": b"2", "base/y.json": b"3",
                                        "base/sub/q.json": b"5"})


def test_tree_hash_changes_with_content(tmp_path):
    root = tmp_path / "tree"
    _write(root, FILES)
    before = tree_hash(root)
    (root / "a.json").write_bytes(b"{ }")
    assert tree_hash(root) != before


def test_of_two_names_equal_when_casefolded_the_first_is_sent(tmp_path):
    root = tmp_path / "tree"
    _write(root, {"base/Stra\u00dfe.json": b"1", "base/Strasse.json": b"2", "base/other.json": b"3"})
    assert [rel for rel, _ in preset_files(root)] == ["base/Strasse.json", "base/other.json"]
    assert left_out(root) == ["base/Stra\u00dfe.json"]
    assert tree_hash(root) == _formula({"base/Strasse.json": b"2", "base/other.json": b"3"})
    assert zipfile.ZipFile(io.BytesIO(zips.pack(root))).namelist() == ["base/Strasse.json", "base/other.json"]


@pytest.mark.parametrize("generated,sent", [
    ((), "Strasse"),                                     # neither: the first in sorted order
    (("base/Strasse", "base/Stra\u00dfe"), "Strasse"),    # both: the same
    (("base/Strasse",), "Strasse"),
    (("base/Stra\u00dfe",), "Stra\u00dfe"),
])
def test_of_two_presets_the_generated_one_is_sent(tmp_path, generated, sent):
    other = "Stra\u00dfe" if sent == "Strasse" else "Strasse"
    root = tmp_path / "tree"
    _write(root, {f"base/{stem}{s}": stem.encode() for stem in ("Strasse", "Stra\u00dfe") for s in (".info", ".json")})
    both = [f"base/{sent}.info", f"base/{sent}.json"]
    assert [rel for rel, _ in preset_files(root, generated=generated)] == both
    assert left_out_for(root, generated=generated) == [(f"base/{other}{s}", f"base/{sent}{s}") for s in (".info", ".json")]
    assert tree_hash(root, generated) == _formula({rel: sent.encode() for rel in both})
    assert zipfile.ZipFile(io.BytesIO(zips.pack(root, generated=generated))).namelist() == both


@pytest.mark.parametrize("files,sent,left", [
    # an info with no rival of its own goes up, whichever json wins
    (["Strasse.json", "Stra\u00dfe.json", "Stra\u00dfe.info"], ["Strasse.json", "Stra\u00dfe.info"],
     [("Stra\u00dfe.json", "Strasse.json")]),
    (["Strasse.json", "Strasse.info", "Stra\u00dfe.info"], ["Strasse.info", "Strasse.json"],
     [("Stra\u00dfe.info", "Strasse.info")]),
    # names of json and info that differ, with nothing else like them: the Hub takes both, both go up
    (["Strasse.info", "Stra\u00dfe.json"], ["Strasse.info", "Stra\u00dfe.json"], []),
    # both kinds have a rival: the preset that has both, though another name of each kind sorts before it
    (["Strasse.json", "Stra\u00dfe.json", "STRASSE.info", "Stra\u00dfe.info"], ["Stra\u00dfe.info", "Stra\u00dfe.json"],
     [("STRASSE.info", "Stra\u00dfe.info"), ("Strasse.json", "Stra\u00dfe.json")]),
])
def test_json_and_info_are_chosen_together(tmp_path, files, sent, left):
    root = tmp_path / "tree"
    _write(root, {name: b"x" for name in files})
    assert [rel for rel, _ in preset_files(root)] == sent
    assert left_out_for(root) == left
