"""Read aggregate storage usage for the connected Enterprise database."""
from __future__ import annotations

import hashlib
import json
import shutil

from ..health import probes


def snapshot():
    from .. import get
    proc = probes._default_process()
    store = get(proc)
    with store.read.helper() if proc == "helper" else store.read.task("status") as tx:
        tx.cur.execute("SET LOCAL statement_timeout = '3s'")
        tx.cur.execute("SELECT oid, pg_database_size(oid), inet_server_addr()::text, inet_server_port() "
                       "FROM pg_database WHERE datname = current_database()")
        oid, size, host, port = tx.cur.fetchone()
    db = probes._read_database_xml()
    server = db["server"]
    identity = [db["mode"], server.get("host"), server.get("port"), server.get("database"), oid, host, port]
    key = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    free = None
    if db["mode"] == "local":
        cluster = probes._cluster_info_safe()
        if cluster and cluster.data_dir:
            try:
                free = shutil.disk_usage(cluster.data_dir).free
            except OSError:
                pass
    return {"source": key, "pg_bytes": int(size), "pg_free": free}
