"""The in-app edit rules the PC sync needs, copied from the server's profiles.inapp (port of inapp.py).

Keep IGNORE, norm, diff and is_reset identical to the server's copy, and fit_variants to the server's
profiles.generate `_fit_variants`: the installer's
"edited / deleted in the app after the build" check must agree with what the builder carried over.
"""
import json
from pathlib import Path

if __package__:
    from .store import win_long_path
else:  # loaded by file path (the server's parity tests): no package, so no long-path prefix
    def win_long_path(path, tree=False):  # stand-in: the path as given
        return Path(path)

# bookkeeping the apps or the generator own; never treated as an edit
IGNORE = {"name", "inherits", "from", "version", "filament_settings_id", "filament_id", "updated_time", "setting_id",
          "user_id", "base_id", "is_custom_defined", "instantiation", "filament_notes", "compatible_printers"}


def load(path: Path) -> dict:
    """A preset JSON object; ValueError when the file is not a JSON object."""
    with open(win_long_path(path), encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def norm(v):
    return [str(x) for x in v] if isinstance(v, list) else str(v)


def diff(installed: dict, live: dict) -> dict:
    """{key: live value} for every key the app changed or added."""
    return {k: v for k, v in live.items() if k not in IGNORE and (k not in installed or norm(v) != norm(installed[k]))}


def fit_variants(value, src_variants, variants):
    """`value` (one entry per name in `src_variants`, the live preset's filament_extruder_variant) fitted to
    `variants` as the server's profiles.generate `_fit_variants` fits a carried in-app value: by variant name, a
    variant `src_variants` lacks taking the first entry. None when that step would leave `value` as it is (not a list
    of 2 or more, no live variant list of the same length, or nothing to fit to)."""
    if not isinstance(value, list) or len(value) <= 1 or not variants or len(value) == len(variants):
        return None
    src = [str(x) for x in src_variants] if isinstance(src_variants, list) else None
    if src is None or len(src) != len(value):
        return None
    return [value[src.index(x)] if x in src else value[0] for x in variants]


def is_reset(snapshot: set[str], live: set[str]) -> bool:
    """More than a quarter of the installed presets vanished at once: an app reset, not deletions."""
    snap = {n.casefold() for n in snapshot}
    have = {n.casefold() for n in live}
    return bool(snap) and len(snap - have) > len(snap) / 4
