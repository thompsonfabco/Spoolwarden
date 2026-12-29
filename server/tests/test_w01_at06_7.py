"""AT06-7, second half: a colliding Enterprise row stops validation; after the choice to keep it, validation passes
and neither the source nor the row has changed."""
from __future__ import annotations

from spoolwarden.enterprise.store import conversion_validate as cv
from spoolwarden.import_adapters import core
from test_w01_at06_5 import ARTIFACTS, CONTENT, DIGEST, artifact
from test_w01_t06_5 import RUN, STAGED, check, connection, imported, source  # noqa: F401


def test_a_collision_is_resolved_with_the_source_unchanged(connection, source):
    artifact(source)
    before = core.fingerprint(source)
    wrong = len(CONTENT) + 1     # the Enterprise record of the same artifact, with another length
    connection.execute(f"INSERT INTO {STAGED} (digest, byte_length, chunk_count) VALUES (%s, %s, 1)", (DIGEST, wrong))
    imported(connection, source, ARTIFACTS)
    report = check(connection, source, ARTIFACTS)
    assert [(f.store, f.table, f.kind) for f in report.findings] == [("O40", STAGED, "collision")]
    cv.resolve(connection, RUN, report.revision, STAGED, report.findings[0].key, "existing")
    assert check(connection, source, ARTIFACTS).ok
    assert core.fingerprint(source) == before
    assert connection.execute(f"SELECT byte_length FROM {STAGED} WHERE digest = %s", (DIGEST,)).fetchone()[0] == wrong
