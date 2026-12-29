"""Local native adapter for SuperSlicer filament presets."""
import os
from pathlib import Path
import sys

from . import prusa, studio
from .export_install import NativeAdapter


def destination():
    root = os.environ.get("SPOOLWARDEN_SUPERSLICER_DATADIR")
    if not root or not Path(root).is_absolute():
        raise ValueError("set SPOOLWARDEN_SUPERSLICER_DATADIR to the active SuperSlicer configuration folder")
    return Path(root) / "filament"


def running():
    if sys.platform == "win32":
        return any(image in studio._tasklist(image).lower() for image in ("superslicer.exe", "superslicer_console.exe"))
    app = studio._LinuxApp("superslicer", (), "SuperSlicer.png")
    return studio._running("superslicer.exe", None, None, app, "SuperSlicer")


ADAPTER = NativeAdapter("superslicer", "ini", 1, destination, running, prusa.validate, "SuperSlicer", prusa.first_layer)  # how PC Sync installs SuperSlicer presets
