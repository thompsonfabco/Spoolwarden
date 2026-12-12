"""Scoped virtual endpoint configuration. Device identifiers never leave this repository's public projection."""


def page(tx, offset, limit):
    tx.cur.execute("SELECT ctx.has('production.gateway.status',1::smallint) AND "
                   "ctx.has('production.fleet.view',1::smallint) AND ctx.has('printers.manage',1::smallint)")
    if not tx.cur.fetchone()[0]:
        return None
    tx.cur.execute("SELECT endpoint_id,slug,display_name,kind,revision,ctx.production_endpoint_state(endpoint_id) "
                   "FROM v_self.production_gateway_endpoint "
                   "ORDER BY endpoint_id OFFSET %s LIMIT %s", (offset, limit))
    return [{"id": str(row[0]), "slug": row[1], "display_name": row[2], "kind": row[3],
             "revision": row[4], "enabled": row[5] == "enabled", "reviewed": row[5] in ("disabled", "enabled")} for row in tx.cur.fetchall()]


def client_page(tx, offset, limit):
    """The endpoints a bound service account may use, in the shape page() answers for a user."""
    tx.cur.execute("SELECT ctx.production_gateway_client_endpoints(%s::integer, %s::integer)", (offset, limit))
    return tx.cur.fetchone()[0]


def review(tx, kind, target):
    tx.cur.execute("SELECT ctx.production_endpoint_review(%s,%s)", (kind, target))
    return tx.cur.fetchone()[0]


def configure(tx, endpoint_id, revision, slug, display_name, kind, target, digest):
    tx.cur.execute("SELECT outcome,id,binding_revision FROM api.production_configure_endpoint("
                   "%s,%s,%s,%s,%s,%s,%s)", (endpoint_id, revision, slug, display_name, kind, target, digest))
    return tx.cur.fetchone()
