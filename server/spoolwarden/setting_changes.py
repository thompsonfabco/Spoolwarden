"""Allowlisted, typed setting changes for the existing Hub and Enterprise history event."""
from __future__ import annotations

from . import config, logging_cfg
from .station import voice

# Values copied into the audit record must fall in one of these closed public vocabularies.
_CHOICES = {"appearance.theme": config.LOOKS, "station.tts": ("auto", "espeak"),
            "station.voice": tuple(voice.VOICES),
            "local_intake.tier": ("auto", "cpu", "gpu"), "log_level": logging_cfg.LEVELS}
_NUMBERS = {"reads_per_day": (1, 100000), "intake.history_keep": (0, 500)}  # Public bounded counts.
_FLAGS = {"web.public_changes", "web.printer_changes", "label_reader.share_corrections"}  # Public boolean switches.


def _display(key, value):
    if key in _CHOICES and type(value) is str and value in _CHOICES[key]:
        return value
    if key in _NUMBERS and type(value) is int and _NUMBERS[key][0] <= value <= _NUMBERS[key][1]:
        return str(value)
    if key in _FLAGS and type(value) is bool:
        return str(value).lower()
    return "?"


def setting_changes(before, after):
    rows = []
    for key in sorted(set(after) & (_CHOICES.keys() | _NUMBERS.keys() | _FLAGS)):
        old, new = _display(key, before.get(key)), _display(key, after[key])
        if old != new:
            rows.append(f"{key}: {old} → {new}")
    return {"changes": ", ".join(rows)} if rows else {}
