"""Opt-in offline speech recognition for reviewed label corrections."""
from __future__ import annotations

from functools import lru_cache
from importlib.util import find_spec
import json
import logging
import os
from pathlib import Path
import re

log = logging.getLogger(__name__)
MODEL_ENV = "SPOOLWARDEN_P4_STT_MODEL"
MATERIALS = frozenset(("PLA", "PETG", "ABS", "ASA", "TPU", "TPE", "PA", "PC", "PVA", "HIPS", "PET", "PP"))


class Unavailable(Exception):
    """The local model or engine could not process the recording."""


def model_path():
    raw = os.environ.get(MODEL_ENV)
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        return None
    if not (path / "am" / "final.mdl").is_file() or not (path / "conf" / "model.conf").is_file():
        return None
    return path


def available():
    return model_path() is not None and find_spec("vosk") is not None


@lru_cache(maxsize=1)
def _model(path):
    # Suppress native diagnostic output; never log spoken text.
    from vosk import Model, SetLogLevel
    SetLogLevel(-1)
    return Model(model_path=str(path))


def parse_correction(text):
    if not isinstance(text, str) or len(text) > 160:
        return None
    match = re.fullmatch(r"correct ([a-z]+) to ([a-z0-9][a-z0-9 .-]{0,126})",
                         " ".join(text.casefold().split()))
    if not match:
        return None
    field, value = match.groups()
    if field not in ("name", "vendor", "material"):
        return None
    if field == "material":
        value = value.replace(" ", "").upper()
        if value not in MATERIALS:
            return None
    return field, value


def correction(pcm):
    path = model_path()
    if path is None:
        raise Unavailable()
    try:
        from vosk import KaldiRecognizer
        reader = KaldiRecognizer(_model(path), 16000)
        pieces = []
        for start in range(0, len(pcm), 4000):
            if reader.AcceptWaveform(pcm[start:start + 4000]):
                pieces.append(json.loads(reader.Result())["text"])
        pieces.append(json.loads(reader.FinalResult())["text"])
        return parse_correction(" ".join(pieces))
    except Exception as exc:  # noqa: BLE001 - optional native backend must not break touch review
        log.warning("Local speech recognition failed: %s", type(exc).__name__)
        raise Unavailable() from None
