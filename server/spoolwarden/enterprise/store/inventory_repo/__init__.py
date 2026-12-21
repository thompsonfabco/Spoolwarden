"""The native inventory on PostgreSQL: the storage port of `spoolwarden.inventory.repository` over schema inventory."""
from __future__ import annotations

from .provider import PostgresStoreProvider

__all__ = ["PostgresStoreProvider"]
