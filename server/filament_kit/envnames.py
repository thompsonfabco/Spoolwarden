"""Environment reads that accept a new name and an old one: `env_first(new, old)` returns the new name's value when it
is set, else the old name's, else the default.

A variable is "set" when it is present in the environment, even with an empty value. That is how the program reads
its path variables today (`os.environ.get("FK_STATE", default)` keeps an empty value), so a caller that swaps its read
for `env_first` keeps the same behaviour. A caller that treats an empty value as unset (`if os.environ.get(...)`) tests
the returned value itself.

The unit files under install/systemd/ keep setting the old names, so a read of a name a unit file sets keeps working
only because the old name is still read here.
"""
from __future__ import annotations

import os
from collections.abc import Mapping

NEW_PREFIX = "SPOOLWARDEN_"                  # the new name of a runtime variable starts with this
OLD_PREFIXES = ("FILAMENT_KIT_", "FK_")      # the old names start with one of these


def env_first(new: str, old: str, default: str | None = None,
              environ: Mapping[str, str] | None = None) -> str | None:
    """The value of `new` if it is set, else the value of `old` if it is set, else `default`.

    `environ` is the mapping to read; without it, `os.environ` is read at call time."""
    env = os.environ if environ is None else environ
    if new in env:
        return env[new]
    if old in env:
        return env[old]
    return default


def new_name(old: str) -> str:
    """The new name for an old one: `FK_STATE` and `FILAMENT_KIT_ACTOR` become `SPOOLWARDEN_STATE` and
    `SPOOLWARDEN_ACTOR`. A name that has neither old prefix is an error."""
    for prefix in OLD_PREFIXES:
        if old.startswith(prefix) and len(old) > len(prefix):
            return NEW_PREFIX + old[len(prefix):]
    raise ValueError(f"not an old variable name: {old!r}")


def env_for_old(old: str, default: str | None = None, environ: Mapping[str, str] | None = None) -> str | None:
    """`env_first` for an old name, with the new name derived from it by `new_name`."""
    return env_first(new_name(old), old, default, environ)
