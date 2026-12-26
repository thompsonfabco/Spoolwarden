"""The storage port of the native inventory: what the domain code asks of a store, and nothing about how.

The rules (validation, weights, which fields a list may sort and filter by, record shapes, errors) stay in
`inventory_database`, `inventory_meta` and `observations`. A store only keeps, finds and orders.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, ContextManager, Iterator, Protocol, runtime_checkable

SAVE_MARK = "_sw_save"  # the payload key that says which save made a spool; no answer of the service shows it
PRIVATE_PREFIX = "_sw_"  # a key of a spool's record with this start is the Hub's own: no answer shows it, no client sets it


@dataclass(frozen=True)
class SortKey:
    """One part of a list's order. The record id, ascending, always breaks what is left of a tie."""

    path: str | None            # dotted path in the document (`filament.name`); None sorts by the id
    descending: bool = False    # largest first
    nocase: bool = False        # text compares without regard to case
    empty_last: bool = False    # records without the value come after those with it, in both directions


@dataclass(frozen=True)
class Match:
    """One filter of a list: the value at `path` must satisfy one of `options`."""

    path: str                                   # dotted path in the document
    options: tuple[tuple[str, object], ...]     # (`empty`, None), (`equals`, text), (`contains`, text), (`number`, int)


@dataclass(frozen=True)
class Selection:
    """Which records a list shows, and in what order."""

    matches: tuple[Match, ...] = ()     # every one must hold
    order: tuple[SortKey, ...] = ()     # most significant first
    active_only: bool = False           # leave out archived records


@runtime_checkable
class InventoryRepository(Protocol):
    """Vendors, filaments and spools. A `kind` is one of those three words; a document is the JSON text of a record
    with its `id` and its parents nested (`spool.filament.vendor`)."""

    def check_version(self) -> None:
        """InventoryError 503 when the store is not one this program reads."""

    def write(self) -> ContextManager[None]:
        """One write transaction, alone among writers, committed on a normal exit."""

    def snapshot(self) -> ContextManager[None]:
        """One view of the data for the reads inside it."""

    def document(self, kind: str, key: int) -> str | None: ...

    def reference(self, kind: str, key: int) -> str | None:
        """`document` of a record that a write only refers to: other writes may refer to it at the same time."""

    def documents(self, kind: str, *, active_only: bool = False) -> Iterator[str]:
        """Every document, by id."""

    def count(self, kind: str, selection: Selection) -> int: ...

    def select(self, kind: str, selection: Selection, *, limit: int | None, offset: int) -> list[str]: ...

    def payload_values(self, kind: str, field: str) -> Iterator[object]:
        """The value of `field` in each record of a kind, by id."""

    def active_spools_by_tag(self, canonical: Callable[[object], str | None], uid: str) -> list[tuple[int, int]]:
        """(spool, filament) ids of at most two active spools whose `extra.nfc_id` reads as `uid`."""

    def spool_by_save(self, save: str, number: int) -> tuple[int, str] | None:
        """(id, request digest) of spool `number` of a save."""

    def unless_saved(self, create: Callable[[], dict]) -> dict | None:
        """`create()`, or None when another writer made this save's spool first."""

    def spools_of_save(self, save: str) -> list[tuple[int, int, str, str]]:
        """(number, id, registered, digest) of every spool of a save, by number and id."""

    def payload(self, kind: str, key: int) -> str:
        """The stored text of one record."""

    def insert(self, kind: str, values: dict[str, object]) -> int:
        """Store a new record (`payload`, and the parent's id column) and return its id, which no record had before."""

    def update(self, kind: str, key: int, values: dict[str, object]) -> None: ...

    def references(self, child: str, parent: str, key: int) -> int:
        """How many records of `child` name record `key` of `parent`."""

    def delete(self, kind: str, key: int) -> None: ...

    def check_readable(self) -> None:
        """Fail when the three kinds cannot be read together."""


@runtime_checkable
class MetaRepository(Protocol):
    """Custom field definitions and settings. A field row is
    (entity, key, name, order, unit, field_type, default_value, choices, multi_choice), in the stored form."""

    def transaction(self) -> ContextManager[None]:
        """One write transaction, committed on a normal exit."""

    def fields(self, entity: str) -> list[tuple]:
        """The rows of an entity, by order, then key."""

    def field(self, entity: str, key: str) -> tuple | None: ...

    def field_type(self, entity: str, key: str) -> str | None: ...

    def add_field(self, entity: str, key: str, values: dict[str, object]) -> None: ...

    def change_field(self, entity: str, key: str, values: dict[str, object]) -> None:
        """Set everything but the type."""

    def setting(self, key: str) -> str | None: ...

    def put_setting(self, key: str, value: str) -> None: ...


class ObservationRepository(Protocol):
    """Empty-reel weights and print ratings, kept per inventory (`authority`)."""

    def transaction(self) -> ContextManager[None]:
        """One transaction, committed on a normal exit."""

    def lock(self) -> None:
        """Keep other writers out for the rest of the transaction."""

    def add_tare(self, row: tuple) -> bool:
        """Store (authority, spool, registered, vendor, line, construction, revision, grams, uncertainty);
        False when that spool registration already gave a weight."""

    def tare_samples(self, authority: str, context: tuple) -> list[tuple[int, float, float]]:
        """(spool, grams, uncertainty) for (vendor, line, construction, revision), by spool."""

    def rating(self, authority: str, entry: str) -> tuple[str, str] | None:
        """(product, facts) of one rating."""

    def add_rating(self, authority: str, product: str, entry: str, facts: str) -> None: ...

    def ratings_of(self, authority: str, product: str) -> list[str]:
        """The facts of a product's ratings, the last added first."""


class StoreProvider(Protocol):
    """How the native inventory service reaches its store. The caller checks the database mode before each call.

    Optional, and only the PostgreSQL store has them: `open_observations()`, a context that gives an
    `ObservationRepository` (without it the service has no observation route), and `receipted(claim, apply)` on the
    repository `open` gives (without it an `Idempotency-Key` is ignored)."""

    unavailable: tuple[type[BaseException], ...]    # errors that mean the store cannot be used now (503)
    rejected: tuple[type[BaseException], ...]       # errors that mean the store refused the record (422)

    def open(self) -> ContextManager[InventoryRepository]:
        """A repository for one request."""

    def open_read_only(self) -> ContextManager[InventoryRepository]:
        """A repository that cannot write, with a short wait."""

    def probe(self) -> None:
        """Fail when the store cannot be read and written."""

    def meta_exists(self) -> bool: ...

    def open_meta(self, *, write: bool) -> ContextManager[MetaRepository]: ...
