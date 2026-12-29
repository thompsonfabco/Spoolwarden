"""The reads of `ops.digest_schedule` (O23) that `forms.Records` does not give; each takes the caller's transaction."""
from __future__ import annotations

from typing import Any

from . import forms


def count(tx: Any) -> int:
    """How many users have a schedule."""
    tx.cur.execute("SELECT count(*) FROM ops.digest_schedule")
    return int(tx.cur.fetchone()[0])


def locked(tx: Any) -> list[dict[str, Any]]:
    """Every schedule, its row held (FOR UPDATE) until the transaction ends."""
    tx.cur.execute("SELECT * FROM ops.digest_schedule ORDER BY user_ref FOR UPDATE")
    return forms.Records._rows(tx.cur)
