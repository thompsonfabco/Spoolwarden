"""A list's filters and order, applied to composed documents.

The SQLite store answers a list with `json_extract`, NOCASE and LIKE over the whole table. PostgreSQL has no collation
that gives SQLite's order of mixed value types, so the same rules run here over the documents of one snapshot.
"""
from __future__ import annotations

import json
import string

from spoolwarden.inventory.repository import Match, Selection

_FOLD = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)  # SQLite folds the ASCII letters only


def extract(document: dict, path: str) -> object:
    """The value at a dotted path as `json_extract` gives it: true and false as 1 and 0, a list or object as its text."""
    value: object = document
    for part in path.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return value


def archived(document: dict) -> bool:
    value = extract(document, "archived")
    return not (value is None or value == 0)


def _fits(value: object, how: str, wanted: object) -> bool:
    if how == "empty":
        return value is None
    if value is None:
        return False
    if how == "contains":
        return str(wanted).translate(_FOLD) in str(value).translate(_FOLD)
    return value == wanted      # `number` and `equals`: a number never equals a text


def _matches(document: dict, match: Match) -> bool:
    value = extract(document, match.path)
    return any(_fits(value, how, wanted) for how, wanted in match.options)


def _rank(value: object, nocase: bool) -> tuple:
    """SQLite's order of values: none, then numbers, then texts."""
    if value is None:
        return (0,)
    if isinstance(value, (int, float)):
        return (1, value)
    return (2, value.translate(_FOLD) if nocase else value)


def apply(documents: list[dict], selection: Selection) -> list[dict]:
    """The documents a selection shows, in its order; `documents` come by id, which breaks every tie."""
    found = [d for d in documents
             if all(_matches(d, m) for m in selection.matches) and not (selection.active_only and archived(d))]
    for key in reversed(selection.order):       # stable sorts, least significant first
        def value(document, path=key.path):
            return document["id"] if path is None else extract(document, path)
        found.sort(key=lambda d: _rank(value(d), key.nocase), reverse=key.descending)
        if key.empty_last:
            found.sort(key=lambda d: value(d) is None)
    return found
