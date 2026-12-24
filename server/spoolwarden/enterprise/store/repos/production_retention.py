"""Print files cleaned up after their last use (migration 0080): the setting, the run's steps and what was cleaned."""


def read(tx):
    """(days, last run, files, bytes) or None when nothing was ever set."""
    tx.cur.execute("SELECT keep_days,run_at,run_files,run_bytes FROM production.file_retention WHERE singleton")
    return tx.cur.fetchone()


def read_as_helper(tx):
    """`read` for the command line as root, whose role reaches the setting through its functions only."""
    tx.cur.execute("SELECT keep_days,run_at,run_files,run_bytes FROM api.production_file_retention_read()")
    return tx.cur.fetchone()


def save_as_helper(tx, days):
    tx.cur.execute("SELECT api.production_file_retention_save(%s::integer)", (days,))


def may_change(tx) -> bool:
    tx.cur.execute("SELECT ctx.has('production.settings.manage',2::smallint)")
    return tx.cur.fetchone()[0] is True


def save(tx, days):
    tx.cur.execute("INSERT INTO production.file_retention(keep_days) VALUES(%s) "
                   "ON CONFLICT(singleton) DO UPDATE SET keep_days=excluded.keep_days", (days,))


def begin(tx) -> bool:
    tx.cur.execute("SELECT api.production_file_cleanup_begin()")
    return tx.cur.fetchone()[0]


def candidates(tx, days=None):
    """(digest, bytes, held in the database) of each file a run would remove."""
    tx.cur.execute("SELECT digest,byte_length,stored FROM api.production_file_cleanup_candidates(%s::integer)", (days,))
    return tx.cur.fetchall()


def take(tx, digest, files) -> bool:
    tx.cur.execute("SELECT api.production_file_cleanup_take(%s,%s)", (digest, files))
    return tx.cur.fetchone()[0]


def marked(tx):
    tx.cur.execute("SELECT api.production_file_cleanup_marked()")
    return [row[0] for row in tx.cur.fetchall()]


def still(tx, digest) -> bool:
    tx.cur.execute("SELECT api.production_file_cleanup_still(%s)", (digest,))
    return tx.cur.fetchone()[0]


def cleaned_at(tx, artifact_id):
    tx.cur.execute("SELECT ctx.production_file_cleaned_at(%s)", (artifact_id,))
    value = tx.cur.fetchone()[0]
    return value.isoformat() if value is not None else None
