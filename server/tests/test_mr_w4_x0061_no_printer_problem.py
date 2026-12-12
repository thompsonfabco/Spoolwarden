"""RTA-X0061: a build with product lines but no Bambu Lab printer known to the Hub said "Presets built: 0. Problems:
none." The build now carries a problem row that names the missing printer and how to add one; a build with a printer,
one without lines, and one that builds Orca Slicer presets carry no such row."""
from __future__ import annotations

import test_builds as TB
import test_generate as TG
import test_generate_orca as TO
from test_cli_presets import run, sm  # noqa: F401  (sm is the fixture)
from test_presets_updates import env  # noqa: F401  (env is the fixture)

from spoolwarden.bridge import registry
from spoolwarden.profiles import builds, generate as G

NO_PRINTER = "no Bambu Lab printer"  # the part of the problem row the checks look for


def _no_printer_rows(problems):
    return [p for p in problems if NO_PRINTER in p]


def test_lines_without_a_printer_give_a_problem_row(tmp_path):
    manifest, _ = TG.build(tmp_path, TG.SUNLU, models=[])
    assert manifest["presets"] == []
    rows = _no_printer_rows(manifest["problems"])
    assert len(rows) == 1 and "sudo spoolwarden printer add" in rows[0]


def test_a_printer_or_no_lines_gives_no_such_row(tmp_path):
    manifest, _ = TG.build(tmp_path, TG.SUNLU)
    assert manifest["presets"] and not _no_printer_rows(manifest["problems"])
    manifest, _ = TG.build(tmp_path, [], models=[], out="none")
    assert not _no_printer_rows(manifest["problems"])


def test_an_orca_target_with_printers_gives_no_such_row(tmp_path):
    orca = TO.target(tmp_path)
    store = TG.bbl.Store(TG.presets())
    manifest, _ = G.build_all(filaments=TG.SUNLU, models=[], store=store, library=TG.make_lib(), lines={}, live=None,
                              snapshot=None, deleted_before=set(), restore_deleted=False, out_dir=tmp_path / "o",
                              now=TG.NOW, orca=orca)
    assert TO.onames(manifest) == [TO.sv08("0.4"), TO.sv08("0.6"), TO.sv08("1.0")]
    assert all(row["target"] == G.ORCA for row in manifest["presets"])
    assert not _no_printer_rows(manifest["problems"])


def test_the_build_command_shows_it(env, capsys):  # noqa: F811
    for pid in list(registry.load()):
        registry.remove(pid)
    TB.synced(env)
    rc, out, _ = run(capsys, "presets", "build")
    flat = " ".join(out.split())
    assert rc == 0 and "Problems: none." not in flat
    assert NO_PRINTER in flat and "needs a look" in flat
    assert builds.current()["presets"] == 0
