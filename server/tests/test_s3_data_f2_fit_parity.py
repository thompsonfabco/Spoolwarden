"""F2 (Hub half): Slicer Sync compares an installed Orca value with the live one after fitting the live value as the
Hub fits a carried in-app value (pc-sync `inapp.fit_variants`, a copy of profiles.generate `_fit_variants`). If the
two rules part, every install of such a preset is refused again in a loop. This pins them to the same answer."""
import importlib.util
from pathlib import Path

import pytest

from spoolwarden.profiles.generate import _fit_variants

PC_SYNC_INAPP = Path(__file__).resolve().parents[2] / "pc-sync" / "sw_sync" / "inapp.py"  # the sync's copy of the rule
DD, HF, TPU = "Direct Drive Standard", "Direct Drive High Flow", "Direct Drive TPU High Flow"  # Orca variant names
CASES = [  # (carried value, live variant names, the preset's variants)
    (["260", "255", "250", "245", "240", "235"], [DD, HF, TPU, "a", "b", "c"], [DD]),           # the F2 preset: 6 to 1
    (["1", "2", "3"], [HF, DD, TPU], [DD, HF]),                                                    # by name, not position
    (["1", "2", "3"], [HF, TPU, "x"], [DD, HF]),                                                    # a missing name takes the first
    (["1", "2"], [HF, TPU], [DD, HF]),                                                              # same length: left as is
    (["1", "2", "3"], [DD, HF], [DD]),                                                              # lengths disagree: left as is
    (["1", "2"], None, [DD]),                                                                       # no live list: left as is
    (["1", "2"], [DD, HF], [DD, HF]),                                                               # already fits
    (["7"], [DD], [DD, HF]),                                                                        # a single value
    ("0.95", [DD, HF], [DD]),                                                                       # not a list
    (["1", "2"], [DD, HF], []),                                                                     # nothing to fit to
]


def _pc():
    spec = importlib.util.spec_from_file_location("pc_sync_sw_sync_inapp_fit", PC_SYNC_INAPP)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("value, src, variants", CASES)
def test_the_hub_and_the_sync_fit_a_carried_value_alike(value, src, variants):
    mine = {"nozzle_temperature": value}
    cfg = {"name": "preset", **mine}
    _fit_variants(cfg, mine, variants, src, [])
    pc = _pc().fit_variants(value, src, variants)
    assert (value if pc is None else pc) == mine["nozzle_temperature"] == cfg["nozzle_temperature"]
