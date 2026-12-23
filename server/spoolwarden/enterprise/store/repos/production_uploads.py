"""Restricted operations on temporary upload reservations and immutable artifact references."""
from .. import jsonb, pool


def guard(tx, kind, upload_id=None):
    tx.cur.execute("SELECT api.production_upload_guard(%s,%s)", (kind,upload_id))
    return tx.cur.fetchone()[0]


def reserve(tx, size, digest, filename, project, free):
    tx.cur.execute("SELECT * FROM api.production_upload_create(%s,%s,%s,%s,%s)", (size,digest,filename,project,free))
    return tx.cur.fetchone()


def locked(tx, upload_id):
    tx.cur.execute("SELECT * FROM api.production_upload_lock(%s)", (upload_id,))
    row = tx.cur.fetchone()
    return dict(zip((col.name for col in tx.cur.description), row)) if row else None


def advance(tx, upload_id, offset, size):
    tx.cur.execute("SELECT api.production_upload_advance(%s,%s,%s)", (upload_id,offset,size))
    return tx.cur.fetchone()[0]


def attest(tx, upload_id, digest, manifest, manifest_hash):
    tx.cur.execute("SELECT api.production_upload_verify(%s,%s,%s,%s)",
                   (upload_id,digest,jsonb(manifest) if manifest is not None else None,manifest_hash))
    return tx.cur.fetchone()[0]


def commit(tx, upload_id):
    tx.cur.execute("SELECT api.production_upload_commit(%s)", (upload_id,))
    return tx.cur.fetchone()[0]


def cancel(tx, upload_id):
    tx.cur.execute("SELECT api.production_upload_cancel(%s)", (upload_id,))
    return tx.cur.fetchone()[0]


def reap(tx, upload_id, scratch_exists):
    tx.cur.execute("SELECT * FROM api.production_upload_reap(%s,%s)", (upload_id,scratch_exists))
    return tx.cur.fetchone()



def put_chunk(tx, upload_id, offset, data):
    """Store one chunk and advance the offset, or neither."""
    tx.cur.execute("SELECT api.production_upload_put_chunk(%s,%s,%s)", (upload_id,offset,data))
    return tx.cur.fetchone()[0]


def read_chunk(tx, upload_id, offset):
    tx.cur.execute("SELECT data,chunk_sha256 FROM api.production_upload_read_chunk(%s,%s)", (upload_id,offset))
    return tx.cur.fetchone()


def publish(tx, upload_id, seconds):
    # The copy grows with the file. Set local to this transaction; every other keeps the role's limit.
    tx.cur.execute("SELECT set_config('statement_timeout', %s, true)", (f"{int(seconds)}s",))
    pool.allow_slow_statement(tx.cur, seconds)
    tx.cur.execute("SELECT api.production_upload_publish(%s)", (upload_id,))
    return tx.cur.fetchone()[0]


def discard(tx, upload_id):
    tx.cur.execute("SELECT api.production_upload_discard(%s)", (upload_id,))
    return tx.cur.fetchone()[0]


def claim(tx, upload_id):
    """Take the upload's locks for this transaction without waiting. False: it is in work, so leave it."""
    tx.cur.execute("SELECT api.production_upload_claim(%s)", (upload_id,))
    return tx.cur.fetchone()[0]


def blob_chunk(tx, digest, seq):
    tx.cur.execute("SELECT data,chunk_sha256,chunk_count FROM api.production_blob_chunk(%s,%s)", (digest,seq))
    return tx.cur.fetchone()


def expired(tx):
    tx.cur.execute("SELECT * FROM api.production_upload_expired()")
    return [row[0] for row in tx.cur.fetchall()]
