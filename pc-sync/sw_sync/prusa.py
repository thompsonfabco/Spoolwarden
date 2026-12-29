"""Local adapter for the Hub's version 1 PrusaSlicer filament export."""
import math
import os
from pathlib import Path
import re
import sys

from . import studio
from .export_install import NativeAdapter

FIRST_LAYER = {"temperature": "first_layer_temperature",  # the Hub's setting -> the slicer's one for the first layer
               "bed_temperature": "first_layer_bed_temperature"}


def destination():
    if sys.platform == "win32":
        root = Path(os.environ["APPDATA"])
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    elif sys.platform.startswith("linux"):
        root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        flatpak = Path.home() / ".var/app/com.prusa3d.PrusaSlicer/config/PrusaSlicer/filament"
        if flatpak.is_dir():
            if (root / "PrusaSlicer/filament").is_dir():
                raise ValueError("multiple PrusaSlicer installations")
            return flatpak
    else:
        raise ValueError("unsupported PrusaSlicer platform")
    return root / "PrusaSlicer" / "filament"


def running():
    app = studio._LinuxApp("prusaslicer", ("com.prusa3d.PrusaSlicer",), "PrusaSlicer.png")
    if sys.platform == "darwin":
        import subprocess
        return subprocess.run(["pgrep", "-ix", "prusa-?slicer"], capture_output=True).returncode != 1
    if sys.platform == "win32":
        return any(image in studio._tasklist(image).lower()
                   for image in ("prusa-slicer.exe", "prusa-slicer-console.exe"))
    return studio._running("prusa-slicer.exe", None, None, app, "PrusaSlicer")


def first_layer(data):
    """The preset with the first layer's temperatures too: without them the slicer prints it at 200 with a cold bed.
    Added here and not by the Hub, because Slicer Sync 0.8.2 refuses a file with a setting it does not know."""
    values = dict(line.partition(" = ")[::2] for line in data.decode("ascii").splitlines())
    added = "".join(f"{first} = {values[key]}\n" for key, first in FIRST_LAYER.items()
                    if key in values and first not in values)
    return data + added.encode("ascii")


def validate(name, data):
    limits = {"filament_density": (0.1, 10), "filament_diameter": (0.5, 4),
              "temperature": (1, 500), "bed_temperature": (0, 200),
              "first_layer_temperature": (1, 500), "first_layer_bed_temperature": (0, 200)}
    seen = set()
    for line in data.decode("ascii").splitlines():
        key, separator, value = line.partition(" = ")
        if not separator or key in seen:
            raise ValueError("invalid filament preset")
        seen.add(key)
        if key == "filament_type":
            valid = re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_. -]{0,39}", value)
        elif key == "filament_colour":
            valid = re.fullmatch(r"#[A-Fa-f0-9]{6}", value)
        elif key in limits and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
            low, high = limits[key]
            number = float(value)
            valid = math.isfinite(number) and low <= number <= high
            if "temperature" in key:
                valid = valid and value.isdigit()
        else:
            valid = False
        if not valid:
            raise ValueError("unsupported filament setting")
    if "filament_type" not in seen:
        raise ValueError("missing filament type")


ADAPTER = NativeAdapter("prusa", "ini", 1, destination, running, validate, "PrusaSlicer", first_layer)  # how PC Sync installs PrusaSlicer presets
