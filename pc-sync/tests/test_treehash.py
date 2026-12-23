import hashlib
import io
import zipfile

from sw_sync import zips
from sw_sync.treehash import left_out, preset_files, tree_hash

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
