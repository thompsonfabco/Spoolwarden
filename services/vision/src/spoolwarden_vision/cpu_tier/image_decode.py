"""Photo bytes to a BGR image for both tiers: what OpenCV decodes (JPEG, PNG, WebP), else HEIC/HEIF through
pillow-heif (a declared dependency: phones send HEIC), else None for bytes that are no image."""
from __future__ import annotations

import io
import logging
import threading
from pathlib import Path

import cv2
import numpy as np

log = logging.getLogger(__name__)  # this module's logger (a missing pillow-heif is said once)

_heif_lock = threading.Lock()  # guards the one-time registration below
_heif_ready: list[bool] = []  # holds True once pillow-heif's opener is registered with Pillow (or False if it is missing)


def _heif_opener() -> bool:
    """Register pillow-heif's opener with Pillow once; False when pillow-heif is not installed."""
    with _heif_lock:
        if not _heif_ready:
            try:
                import pillow_heif

                pillow_heif.register_heif_opener()
                _heif_ready.append(True)
            except ImportError:
                log.warning("pillow-heif is not installed: HEIC/HEIF photos cannot be read")
                _heif_ready.append(False)
        return _heif_ready[0]


def decode_bgr(data: bytes) -> np.ndarray | None:
    """The photo as a BGR array, or None when neither OpenCV nor Pillow (with HEIF) can read it."""
    if not data:
        return None
    img = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is not None and img.size:
        return img
    _heif_opener()
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as pil:
            rgb = np.asarray(pil.convert("RGB"))
    except Exception:  # noqa: BLE001 - not an image Pillow knows: the caller refuses it
        return None
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR) if rgb.size else None


def read_bgr(path: str | Path) -> np.ndarray | None:
    """A photo file as a BGR array (HEIC/HEIF included), or None when it cannot be read."""
    try:
        return decode_bgr(Path(path).read_bytes())
    except OSError:
        return None
