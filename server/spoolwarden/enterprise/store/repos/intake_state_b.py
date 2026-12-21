"""The per-printer tables of schema `printer` (stores M03 to M05, M07, M08, M26 and M27)."""
from __future__ import annotations

import math
from typing import Any

from ....bridge import xmlfile
from .forms import Records

SLOT_MAP = Records("printer.slot_map", ("serial",), json_columns=("doc",))  # M03
MANUAL_OFFER = Records("printer.manual_map_offer", ("serial",))  # M04
MAPPING_STATUS = Records("printer.mapping_status", ("serial",), json_columns=("doc",))  # M05
RENAME_INTENT = Records("printer.slot_rename_intent", ("singleton",), json_columns=("doc",))  # M07
SNAPSHOT = Records("printer.slot_snapshot", ("serial",), json_columns=("doc",), touch="saved_at")  # M08
DETECTION = Records("printer.klipper_detection", ("serial",), json_columns=("reasons",))  # M26
KLIPPER_MAP = Records("printer.klipper_slot_map", ("serial",), json_columns=("entries",), version="revision")  # M27


def clean(value: Any) -> Any:
    """`value` as the state files would have kept it: no characters XML cannot hold (jsonb refuses some of them
    too), and no number that is not finite."""
    if isinstance(value, str):
        return xmlfile.clean(value)
    if isinstance(value, dict):
        return {clean(str(k)): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value
