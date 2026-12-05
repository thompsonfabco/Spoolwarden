"""Generate native PrusaSlicer filament presets from inventory records."""
import math
import re


class InventoryPresets(dict):
    """Native file bytes with the settings each record actually contributed."""

    def __init__(self):
        super().__init__()
        self.sources = {}


def generate(filaments, models):
    files = InventoryPresets()
    for filament in filaments:
        identifier = filament.get("id")
        material = filament.get("material")
        if type(identifier) is not int or identifier <= 0 or not isinstance(material, str):
            continue
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_. -]{0,39}", material):
            continue
        settings = {"filament_type": material}
        sources = {"filament_type": "inventory.material"}
        color = filament.get("color_hex")
        if isinstance(color, str) and re.fullmatch(r"[0-9A-Fa-f]{6}", color):
            settings["filament_colour"] = "#" + color.upper()
            sources["filament_colour"] = "inventory.color_hex"
        for source, key, lower, upper in (
            ("diameter", "filament_diameter", 0.5, 4),
            ("density", "filament_density", 0.1, 10),
            ("settings_extruder_temp", "temperature", 1, 500),
            ("settings_bed_temp", "bed_temperature", 0, 200),
        ):
            value = filament.get(source)
            if type(value) in (int, float) and lower <= value <= upper and math.isfinite(value):
                sources[key] = "inventory." + source
                settings[key] = round(value) if "temperature" in key else value
        name = f"Spoolwarden {identifier} {material}.ini"
        files.sources[name] = {"inventory_id": identifier, "fields": sources, "parent": "not_applicable",
                               "catalog_revision": "not_applicable"}
        files[name] = "".join(f"{key} = {value}\n" for key, value in settings.items()).encode()
    return files
