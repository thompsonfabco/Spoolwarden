"""The proof of a loaded scratch database, and what a restored one must not start doing (T08-2, DB-01-T08 5.2).

`prove` runs before the forward migration, on the superuser's connection: the database is then what the archive says it
dumped, or it is not swapped in. `make_inert` runs after the forward migration and before the swap."""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from ....plugins.print_management import artifact_snapshot
from ..repos import forms, pm_webhooks, webhook_outbox
from ..types import DumpManifest
from .journal import Refused
from .pg_dump_restore import _query_dump_origin, restore_data_tables, table_digest

# meta of Bambu Studio's system profiles, whose files (profiles.live_system_file) no dump holds; OrcaSlicer's are in
# profiles.live_file, which every dump holds
_SYSTEM_META = ("system_hash", "system_at", "system_presets")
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
    absent = sorted(name for name in restore_data_tables() - loaded if manifest.row_counts.get(name))
    if absent:
        raise Refused("contents", "the dump has no data for tables the archive records rows of: " + ", ".join(absent))
    from psycopg import sql

    with conn.transaction(), conn.cursor() as cur:
        migrations = _query_dump_origin(cur)[0]
        if migrations != manifest.migrations:
            raise Refused("migrations", "the scratch database does not have the archive's migrations")
        differing = []
        for name in sorted(loaded):
            schema, table = name.split(".", 1)
            digest = table_digest(cur, schema, table)     # also pins the settings the count is read under
            cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(schema, table)))
            if (cur.fetchone()[0], digest) != (manifest.row_counts[name], manifest.table_digests[name]):
                differing.append(name)
    if differing:
        raise Refused("contents", "the loaded tables differ from the archive: " + ", ".join(differing))


@dataclass(frozen=True)
class Inert:
    """What a restore switched off or held, for the owner."""
    held: list[tuple[str, str]]                 # payload blobs the database cannot give whole: (digest, reason)
    rules: list[str]                            # addresses of the webhook rules that were on
    subscriptions: list[tuple[str, str, str]]   # revoked project subscriptions: (owner, name, address)
    library: bool = False                       # the downloaded profile library is gone: it is empty
    system: bool = False                        # Bambu Studio's uploaded system profiles are gone
    rolled_back: bool = False                   # the hold on a library version the owner went back from is gone

    def lines(self) -> list[str]:
        out = [f"Webhook rule switched off: {url}. Turn it on again where webhooks are set up." for url in self.rules]
        out += [f"Project webhook subscription of {owner} revoked: {name or 'unnamed'}, {url}. Nothing is sent until "
                "it is added again with this address." for owner, name, url in self.subscriptions]
        if self.library:
            out.append("The downloaded profile library is not in a backup, so the library is empty now. Fetch it again.")
        if self.rolled_back:
            out.append("You had rolled the library back from a version. That is forgotten: the daily update may install "
                       "it again.")
        if self.system:
            out.append("Bambu Studio's system profiles are not in a backup: send them from its computer again.")
        return out


def make_inert(conn, artifacts_dir: Path) -> Inert:
    """Nothing leaves a restored database before the owner says so (D528). Webhook rules are off, unsent deliveries are
    not sent, and payload blobs the database cannot give whole are held. A project subscription has no off state that
    can be turned on again, so it is revoked and its secret removed."""
    with conn.transaction(), conn.cursor() as cur:
        tx = SimpleNamespace(cur=cur)
        cur.execute("SELECT url FROM delivery.webhook_rule WHERE enabled ORDER BY seq")
        rules = [row[0] for row in cur.fetchall()]
        webhook_outbox.disarm(tx)
        cur.execute("SELECT id, owner_id, description, url FROM delivery.pm_webhook_subscription "
                    "WHERE revoked_at IS NULL ORDER BY owner_id, created_at, id")
        subscriptions = cur.fetchall()
        secrets = forms.Sealed("O42")
        for subscription_id, _owner, _name, _url in subscriptions:
            pm_webhooks.revoke(tx, subscription_id, time.time())
            secrets.delete(tx, subscription_id)
        cur.execute("UPDATE delivery.pm_webhook_delivery SET status = 'dead_letter', next_attempt_at = NULL, "
                    "lease_until = NULL, last_error = 'not sent: restored from a backup' WHERE status = ANY(%s)",
                    (list(_PM_UNSENT),))
        held = artifact_snapshot.reconcile_restored_blobs(cur, artifacts_dir)
        # a dump holds no library versions: a pointer to one that is not there makes the whole library unreadable
        cur.execute("DELETE FROM profiles.library_control WHERE name IN ('current', 'previous') AND NOT EXISTS "
                    "(SELECT 1 FROM profiles.library_version v WHERE v.dir = body->>'dir')")
        library = cur.rowcount > 0
        rolled_back = False
        if library:     # what was last checked or held back was about those versions
            cur.execute("DELETE FROM profiles.library_control WHERE name IN ('last_check', 'rolled_back') "
                        "RETURNING name")
            rolled_back = any(row[0] == "rolled_back" for row in cur.fetchall())
        cur.execute("UPDATE profiles.live_meta SET body = body - %s::text[], updated_at = now() WHERE body ?| %s::text[]"
                    " AND NOT EXISTS (SELECT 1 FROM profiles.live_system_file)", (list(_SYSTEM_META), list(_SYSTEM_META)))
        system = cur.rowcount > 0
    return Inert(held, rules, [(owner, name, url) for _id, owner, name, url in subscriptions], library, system,
                 rolled_back)
