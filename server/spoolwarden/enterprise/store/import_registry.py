"""Which adapter imports which store (T06-1). Every store that moves to PostgreSQL is accounted for exactly once: by
an adapter, by a reason it needs no rows, or as waiting for the batch that moves it. Order is import order.

Only the census and its reconciliation live here; the adapters are in `inventory/import_rows.py` and
`import_adapters/`, which read their sources and nothing else."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable

from ...import_adapters import core, delivery, devices, events, intake, payload, state
from ...inventory import import_rows

REGISTRY_VERSION = 1        # raised when a store is added, removed or given another disposition

CENSUS: dict[str, str] = {      # batch that moves the store -> its store codes
    "T03": "I01 I02 I03 I05 I14 I15 I16 I22 I23 I24 I25 I26 I27 I28 S16 I30",
    "T04-2": "I06 I08 I18 I19 M13 M14 M15 M19 M20 M21 O01 O02 O03 O04b M10 M11 E13a",
    "T04-4": "O06 O07 O08 O09 O10 O11 O12 O13 O14 O15 O23 O24 O25 O26 O27 O28 O29",
    "T04-5": "O16 O18 O19 O20 O21 O22 C34 O42",
    "T04-7": "O40 O41a C02 C04 C10",
    "T04-6": "C01 C03 C05 C06 C07 C08 C09 C11 M18 C12 C13 C14 C15 C16 C17 C18 C19 C21 C36 S04",
    "T04-8": "S10 S12 S13 S14 S15 M03 M04 M05 M07 M08 M12 M16 M22 M26 M27 O17 C35 O43 S08 S09 S26 C29",
}

NO_ROWS: dict[str, str] = {     # store -> why it has no adapter of its own
    "I05": "retired: the dataset identity comes from the cutover row and the selection",
    "I14": "staging pair of the old importer: nothing is kept from it",
    "O43": "the key that only opens secrets, which the O42 adapter seals anew",
    "S16": "the same save receipt and spool effect as I01",
    "O18": "the web unit's event outbox stays its own file (T04-5); a repeated hand-over makes no second event",
    "O19": "the web unit's event outbox stays its own file (T04-5), as O18",
}

# Stores whose batch is not on the line yet; their adapters come with it. (C09 and M18 moved early with T04-7.)
PENDING: tuple[str, ...] = ()

# one table, several stores: the row's `store` column, or its name in ops.hub_document, tells them apart
SHARED_TABLES = ("ops.sealed_secret", "ops.hub_document")

ADAPTERS: tuple[core.Adapter, ...] = (      # parents before children
    *import_rows.ADAPTERS, *events.ADAPTERS, *state.ADAPTERS, *delivery.ADAPTERS, *payload.ADAPTERS,
    *devices.ADAPTERS, *intake.ADAPTERS)


class RegistryError(Exception):
    """The registry does not account for every store exactly once."""


def census() -> list[str]:
    return " ".join(CENSUS.values()).split()


def check(adapters: Iterable[core.Adapter] = ADAPTERS) -> None:
    """RegistryError naming each store that is missing, registered twice or unknown, and each table two adapters
    write."""
    adapters = tuple(adapters)
    claimed = Counter([code for a in adapters for code in a.codes] + list(NO_ROWS) + list(PENDING))
    known = set(census())
    faults = [f"{code}: not registered" for code in sorted(known - set(claimed))]
    faults += [f"{code}: registered {n} times" for code, n in sorted(claimed.items()) if n > 1]
    faults += [f"{code}: not in the census" for code in sorted(set(claimed) - known)]
    tables = Counter(t for a in adapters for t in a.tables if t not in SHARED_TABLES)
    faults += [f"{table}: written by {n} adapters" for table, n in sorted(tables.items()) if n > 1]
    if faults:
        raise RegistryError("; ".join(faults))


def import_tables() -> list[str]:
    """The target tables in import order: what --abandon empties, less the control tables."""
    control = {t for a in ADAPTERS for t in a.control}
    return list(dict.fromkeys(t for a in ADAPTERS for t in a.tables if t not in control))
