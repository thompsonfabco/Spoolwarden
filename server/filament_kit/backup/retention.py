"""Backup retention policy helpers."""
from __future__ import annotations


def keep_days(cfg: dict) -> int:
    """Number of days to keep nightly backups (1..365, default 14)."""
    v = (cfg.get("backup") or {}).get("keep_days", 14)
    return v if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 365 else 14
