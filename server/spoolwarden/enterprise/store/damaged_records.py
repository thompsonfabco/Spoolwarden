"""Which refused records are damaged records of the five stores a conversion compares (ruling D514), and what the
owner does about one (D519). The preflight and `datastore discard-damaged` both decide "damaged" here, nowhere else."""
from __future__ import annotations

from ...import_adapters import core, devices, intake

DAMAGED = {     # stores whose damaged record stops (D514): code -> (the store's name, its file under (state|inventory))
    "M20": ("shopping list", "state", "shopping-list.json"),
    "M14": ("recall list", "state", "inventory-recalls.json"),
    "M19": ("inventory preferences", "state", "inventory-preferences.sqlite3"),
    "M03": ("slot map", "state", "printers/<the printer's folder>/slotmap.xml"),
    "I02": ("extra fields and settings", "inventory", "inventory-meta.db"),
}
COMMAND = "sudo spoolwarden datastore discard-damaged"      # removes the damaged records, after a copy of each file
SLOT_MAP = "M03"                                            # the store kept as one file for each printer
MAP_RECORD = (devices.BAD_RECORD, devices.BAD_VALUE, intake.BAD_PRINTER)  # a slot map's own faults; others: the file's
LINKED = "a link instead of a folder"      # the readers' words for a link among the printer folders (core, intake)
REMAP = "map that printer's slots again in the Hub, which is enough, or "  # the Hub saves a new map over a damaged one
UNFINISHED = "unfinished"   # the word both SQLite readers use for a journal left beside the database (a power cut)
SETTLES = ("a write to it was left unfinished, for example by a power cut, and the Hub finishes or undoes it by itself "
           "at its next save: open the Hub's page or check again in a moment, and restore {path} from a backup only "
           "if this stays")     # what to do about such a journal: it is no damage SQLite cannot repair


def damaged(item: core.Refused) -> bool:
    """A record of a DAMAGED store that the import leaves out. Not: an XML form passed over for the JSON form beside it
    (that is imported), nor a fact about the meta file itself (not a field or setting)."""
    return item.code in DAMAGED and item.reason != core.TORN and " meta record " not in item.place


def linked(item: core.Refused) -> bool:
    """A link stands among the printer folders, or in place of that folder: the link is what has to go."""
    return item.code == SLOT_MAP and item.reason == LINKED


def whole_file(item: core.Refused) -> bool:
    """The file cannot be read as a whole (or the printer folders cannot be listed): no record of it can be removed, and
    the command leaves the file alone. A record's refusal names a place inside the file; a slot map is its own file."""
    if item.code == SLOT_MAP:
        return item.reason not in MAP_RECORD
    return item.place == DAMAGED[item.code][2]


def unfinished(item: core.Refused) -> bool:
    """The SQLite file cannot be read now because a journal stands beside it: a write a power cut (or a write going on
    at this moment) left unfinished, which SQLite rolls back by itself at the next write."""
    return item.code != SLOT_MAP and whole_file(item) and UNFINISHED in item.reason


def refusal(item: core.Refused, source: core.Source) -> tuple[str, str]:
    """(what was found, what to do) for the preflight's refusal of a damaged record."""
    store, root, name = DAMAGED[item.code]
    path = getattr(source, root) / name
    if linked(item):
        folder = source.state / "printers"
        top = item.place == "printers"              # the printers folder itself, not one inside it
        what = f"{folder} is a link" if top else f"A link stands among the printer folders in {folder} ({item.place})"
        return (f"{what}, not a folder: what it points to is not imported.",
                f"remove the link itself (never what it points to) in {folder.parent if top else folder}, then check "
                "again")
    message = f"The {store} record {item.place} cannot be imported: {item.reason}."
    if unfinished(item):
        return message, SETTLES.format(path=path)
    if whole_file(item):
        return message, (f"the file cannot be read as a whole and no command changes it: restore {path} from a "
                         "backup, then check again")
    remap = REMAP if item.code == SLOT_MAP else ""
    return message, (f"{remap}remove the damaged records with `{COMMAND}`, which keeps a copy of the whole file first; "
                     f"or restore {path} from a backup; then check again")


def line_id_refusal(item: core.Refused, source: core.Source) -> tuple[str, str]:
    """(what was found, what to do) for a lines row without a text id (D537). No command removes it."""
    path = source.state / "profiles" / item.place.split(" ", 1)[0]
    return (f"{item.place} cannot be imported: {item.reason}.",
            f"correct or remove that entry in {path}, or restore the file from a backup, then check again")
