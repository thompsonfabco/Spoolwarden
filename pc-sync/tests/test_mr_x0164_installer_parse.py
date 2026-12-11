"""RTA-X0164: the Windows installer's LoadExistingSlicerPaths, run for real on a config.xml PC Sync wrote.

The installer's own [Code] functions (the XML helpers and LoadExistingSlicerPaths) are copied into a small harness
script, compiled with Inno Setup's ISCC and run; AddSlicerEntry and DataDir are stand-ins that record what was read.
config.xml is UTF-8, so a non-ASCII Windows user name must come back unchanged. Needs Windows and Inno Setup 6.
"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from sw_sync import paths_config, statexml, store

ISS = Path(__file__).resolve().parents[1] / "installer" / "spoolwarden-sync.iss"  # the Windows installer script
COPIED = ("ExtractXmlTag", "XmlUnescape", "XmlAttr", "ItemField", "LoadExistingSlicerPaths")  # functions under test
ISCC_PLACES = (("ProgramFiles(x86)", r"Inno Setup 6\ISCC.exe"), ("ProgramFiles", r"Inno Setup 6\ISCC.exe"),
               ("LOCALAPPDATA", r"Programs\Inno Setup 6\ISCC.exe"))  # (folder variable, path under it) of ISCC


def _iscc() -> str | None:
    found = os.environ.get("ISCC") or shutil.which("iscc")
    if found:
        return found
    for var, rest in ISCC_PLACES + (("SystemDrive", r"\Program Files (x86)\Inno Setup 6\ISCC.exe"),):
        base = os.environ.get(var)
        if base and (Path(base) / rest).is_file():
            return str(Path(base) / rest)
    return None


def _function(name: str) -> str:
    text = ISS.read_text(encoding="utf-8")
    start = text.index(f"function {name}")
    return text[start:text.index("\nend;", start) + len("\nend;")]


def _harness(cfg_dir: Path, out_file: Path) -> str:
    copied = "\n\n".join(_function(name) for name in COPIED)
    return f"""[Setup]
AppName=X0164 harness
AppVersion=1
DefaultDirName={{tmp}}\\x0164
CreateAppDir=no
Uninstallable=no
PrivilegesRequired=lowest
OutputDir={out_file.parent}
OutputBaseFilename=x0164-harness

[Code]
var
  Lines: TArrayOfString;

function DataDir: string;
begin
  Result := '{cfg_dir}';
end;

procedure AddLine(S: string);
var
  N: Integer;
begin
  N := GetArrayLength(Lines);
  SetArrayLength(Lines, N + 1);
  Lines[N] := S;
end;

function Flag(B: Boolean): string;
begin
  if B then Result := '1' else Result := '0';
end;

procedure AddSlicerEntry(Kind, LabelText, PathVal: string; Checked, IsCustom: Boolean);
begin
  AddLine(Kind + '|' + LabelText + '|' + PathVal + '|' + Flag(Checked) + '|' + Flag(IsCustom));
end;

{copied}

function InitializeSetup: Boolean;
begin
  AddLine('loaded=' + Flag(LoadExistingSlicerPaths));
  SaveStringsToUTF8File('{out_file}', Lines, False);
  Result := False;
end;
"""


@pytest.mark.skipif(sys.platform != "win32", reason="Inno Setup runs on Windows only")
def test_saved_slicer_paths_load_unchanged_with_a_non_ascii_user_name(tmp_path):
    iscc = _iscc()
    if not iscc:
        pytest.skip("Inno Setup 6 (ISCC.exe) is not installed")
    dirs = store.data_dirs(tmp_path / "data")
    orca = r"C:\Users\José Müller\AppData\Roaming\OrcaSlicer\user\default\filament"
    custom = r"D:\Tools & Orca\presets"
    paths_config.save_slicer_paths(dirs, [
        paths_config.SlicerEntry(kind="orca", label="Orca Slicer", path=orca, enabled=True, custom=False),
        paths_config.SlicerEntry(kind="orca", label='My "Orca" Ünï', path=custom, enabled=False, custom=True),
    ])
    cfg = statexml.xml_path(dirs.config)
    assert "José".encode("utf-8") in cfg.read_bytes()   # PC Sync writes the name as UTF-8
    build = tmp_path / "build"
    build.mkdir()
    out_file = build / "loaded.txt"
    script = build / "harness.iss"
    script.write_text(_harness(cfg.parent, out_file), encoding="utf-8-sig")
    compiled = subprocess.run([iscc, "/Q", str(script)], capture_output=True, text=True, timeout=120)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    subprocess.run([str(build / "x0164-harness.exe"), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], timeout=120)
    lines = re.split(r"\r?\n", out_file.read_text(encoding="utf-8-sig").strip())
    assert lines == [
        f"orca|Orca Slicer|{orca}|1|0",
        f'orca|My "Orca" Ünï|{custom}|0|1',
        "loaded=1",
    ], lines
