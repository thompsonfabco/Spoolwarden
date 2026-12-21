"""The proof of a loaded scratch database, and what a restored one must not start doing (T08-2, DB-01-T08 5.2).

`prove` runs before the forward migration, on the superuser's connection: the database is then what the archive says it
dumped, or it is not swapped in. `make_inert` runs after the forward migration and before the swap."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from ....plugins.print_management import artifact_snapshot
from ..repos import webhook_outbox
from ..types import DumpManifest
from .journal import Refused
from .pg_dump_restore import _query_dump_origin, table_digest

# a project webhook's delivery that has not reached its end: it is not sent from a restored database
_PM_UNSENT = ("queued", "retrying", "sending")


def prove(conn, manifest: DumpManifest, loaded: set[str]) -> None:
    """Every table the load filled (`loaded`, "schema.table") holds the same number of rows with the same digest, under the same migrations.
    An archive without digests cannot be proved and is refused. Catalogues the load does not fill come from the same
    migrations, which are compared."""
    if not manifest.table_digests or set(manifest.table_digests) != set(manifest.row_counts) \
            or not loaded <= set(manifest.table_digests):
        raise Refused("manifest", "the archive does not record a count and a digest for every table, so a restore of "
                      "it cannot be checked: take a new backup")
    with conn.transaction(), conn.cursor() as cur:
        migrations = _query_dump_origin(cur)[0]
        if migrations != manifest.migrations:
            raise Refused("migrations", "the scratch database does not have the archive's migrations")
        differing = []
        for name in sorted(loaded):
            schema, table = name.split(".", 1)
            digest = table_digest(cur, schema, table)     # also pins the settings the count is read under
            cur.execute(f'SELECT count(*) FROM "{schema}"."{table}"')
            if (cur.fetchone()[0], digest) != (manifest.row_counts[name], manifest.table_digests[name]):
                differing.append(name)
    if differing:
        raise Refused("contents", "the loaded tables differ from the archive: " + ", ".join(differing))


def make_inert(conn, artifacts_dir: Path) -> list[tuple[str, str]]:
    """Restored webhook rules are off and no restored delivery is sent; payload blobs the database cannot give whole are
    held. Returns those as (digest, reason)."""
    with conn.transaction(), conn.cursor() as cur:
        webhook_outbox.disarm(SimpleNamespace(cur=cur))
        cur.execute("UPDATE delivery.pm_webhook_delivery SET status = 'dead_letter', next_attempt_at = NULL, "
                    "lease_until = NULL, last_error = 'not sent: restored from a backup' WHERE status = ANY(%s)",
                    (list(_PM_UNSENT),))
        return artifact_snapshot.reconcile_restored_blobs(cur, artifacts_dir)
