"""RTA-X0060, RTA-X0164: the Windows installer reads the files PC Sync writes, in the form PC Sync writes them.

X0060: IsAlreadyPaired looked for `token`, but the pairing token is `token.bin`, so a paired PC was offered pairing
again. X0164: LoadExistingSlicerPaths looked for `<slicer_paths>` with `<kind>`... child elements, but config.xml has
`<slicer-paths as="list">` whose `<item>`s carry the fields as attributes, so the saved paths were never loaded and a
reinstall overwrote custom and disabled entries. Inno Setup's Pascal cannot run here: these tests hold the installer
script to what the Python side writes.
"""
import re
from pathlib import Path

from sw_sync import paths_config, statexml, store

ISS = Path(__file__).resolve().parents[1] / "installer" / "spoolwarden-sync.iss"  # the Windows installer script
FIELDS = ("kind", "label", "path", "enabled", "custom")  # the slicer entry fields the installer reads


def _code() -> str:
    return re.search(r"(?ms)^\[Code\]\s*(.*)\Z", ISS.read_text(encoding="utf-8")).group(1)


def _function(name: str) -> str:
    code = _code()
    start = code.index(f"function {name}")
    return code[start:code.index("\nend;", start)]


def test_already_paired_checks_the_token_file_pc_sync_writes(tmp_path):
    token_name = store.data_dirs(tmp_path).token.name
    body = _function("IsAlreadyPaired")
    assert f"'\\{token_name}'" in body, body


def test_saved_slicer_paths_are_read_in_the_form_config_xml_has(tmp_path):
    dirs = store.data_dirs(tmp_path)
    paths_config.save_slicer_paths(dirs, [
        paths_config.SlicerEntry(kind="orca", label='My "Orca"', path=r"D:\Tools & Orca", enabled=False, custom=True)])
    xml = statexml.xml_path(dirs.config).read_text(encoding="utf-8")
    item = re.search(r"<slicer-paths as=\"list\">\s*<item ([^>]*)/>", xml)
    assert item, xml
    for field in FIELDS:
        assert f' {field}="' in " " + item.group(1), (field, xml)
    body = _function("LoadExistingSlicerPaths")
    assert "'<slicer-paths'" in body and "'</slicer-paths>'" in body, body
    for field in FIELDS:
        assert f"'{field}'" in body, field
    assert "ItemField(" in body and "XmlAttr(" in _function("ItemField")
    unescape = _function("XmlUnescape")
    for entity in ("&quot;", "&lt;", "&gt;", "&amp;"):
        assert entity in unescape, entity
    assert unescape.index("StringChangeEx(S, '&amp;'") > unescape.index("StringChangeEx(S, '&quot;'"), \
        "&amp; must be undone last"
