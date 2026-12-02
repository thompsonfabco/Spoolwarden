"""PostgreSQL store health & panel summary helpers for Setup Console Enterprise routes."""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)


def _db_panel_summary() -> dict | None:
    """Return a redacted PostgreSQL store summary for `/enterprise/overview`, or None if unavailable."""
    try:
        from ...enterprise.store import health as db_health
        return db_health.db_panel_summary()
    except ImportError:
        return None
    except Exception as exc:  # noqa: BLE001
        from ...setup_page import _is_store_unavailable
        if _is_store_unavailable(exc):
            from ...enterprise.store import break_glass
            return {
                "mode": "local",
                "connected": False,
                "pg_major": None,
                "schema_version": None,
                "pool_used": 0,
                "pool_max": 0,
                "last_drill": None,
                "spool_backlog": 0,
                "restore_incomplete": None,
                "break_glass": break_glass.is_active(),
            }
        log.debug("enterprise db_panel_summary skipped", exc_info=True)
        return None


ROUTE_SPECS: tuple = ()
