"""Visibility of an inventory record and the product and vendor it identifies."""


import json


def _global(fields):
    return (fields.get("scope") in (None, "", "public", "global")
            and not any(fields.get(key) for key in ("private", "owner_id", "employee_id", "project_id", "cost_center_id")))


def public_row(row):
    if not isinstance(row, dict) or not _global(row):
        return False
    extra = row.get("extra") or {}
    if not isinstance(extra, dict):
        return False
    flags = {}
    for key in ("scope", "private", "owner_id", "employee_id", "project_id", "cost_center_id"):
        if key in extra:
            value = extra[key]
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    pass
            flags[key] = value
    if not _global(flags):
        return False
    return all(public_row(row[key]) for key in ("filament", "vendor") if row.get(key) is not None)
