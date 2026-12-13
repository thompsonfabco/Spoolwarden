"""RTA-X0235: a product name too long to be a file name on the PC skips every printer x nozzle preset of its line. The
build said so once per skipped preset, each problem repeating the whole name. It now says it once per line and slicer:
the line id, how many presets were skipped, the rule they broke (so a shortened name never hides the cause) and the
first of them shortened."""
from __future__ import annotations

import test_generate as TG
import test_generate_orca as TGO

from spoolwarden.profiles import generate as G

LONG = "PLA+ " + "Extra Long Name " * 20  # a product name whose presets cannot be file names on the PC
SHORT = "PLA+ Short"  # the same line with a name that fits: it builds every preset the long one skips
SKIP = "cannot be a file name on the PC"  # the words of the skip problem


def _skips(manifest):
    return [p for p in manifest["problems"] if SKIP in p]


def _orca(manifest):
    return [p for p in manifest["presets"] if p.get("target") == G.ORCA]


def test_one_problem_per_line_and_slicer(tmp_path):
    manifest, ls = TGO.build(tmp_path, [TG.fil(17, LONG)], presets_orca=True, out="long")
    fits, _ = TGO.build(tmp_path, [TG.fil(17, SHORT)], presets_orca=True, out="short")
    skips = _skips(manifest)
    assert len(skips) == 2, skips                         # Bambu Studio and Orca Slicer, not one per preset
    (lid,) = list(ls)
    for p in skips:
        assert p.startswith(f"{lid}: ") and "skipped" in p
        assert p.count("Extra Long Name") < 5, p          # the name is shortened, not repeated whole
        assert f"longer than {G.MAX_FILE_NAME} characters" in p
    (orca,) = [p for p in skips if "Orca Slicer" in p]
    n_orca = len(_orca(fits))
    assert n_orca > 1 and orca.startswith(f"{lid}: {n_orca} Orca Slicer presets {SKIP}")


def test_the_count_is_the_number_skipped(tmp_path):
    manifest, _ls = TG.build(tmp_path, [TG.fil(17, LONG)], out="long")
    fits, _ = TG.build(tmp_path, [TG.fil(17, SHORT)], out="short")
    (p,) = _skips(manifest)
    assert manifest["presets"] == []
    n = len(fits["presets"])
    assert n > 1 and p.split(": ", 1)[1].startswith(f"{n} presets {SKIP}"), p


def test_the_rule_is_named_when_a_character_is_the_cause():
    p = G.unsafe_names_problem("l1", {"A" * 90 + ":" + "B" * 30})   # the bad character falls in the cut part
    assert "':'" in p and "a character the PC cannot use" in p


def test_every_rule_a_name_breaks_is_named():
    p = G.unsafe_names_problem("l1", {"A" * 250 + ":"})        # too long and a bad character
    assert f"longer than {G.MAX_FILE_NAME} characters" in p and "':'" in p
