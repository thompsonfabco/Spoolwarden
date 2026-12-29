"""The import reports (inventory.import_report): the rows of I15 and I16, from and to `ImportReport.to_dict()`."""
from __future__ import annotations

import json

_JSON = ("fields", "settings", "anomalies", "printers", "printers_pending", "notes")  # columns that hold jsonb


def add(cursor, report: dict) -> None:
    identity, counts = report["identity"], report["counts"]
    cursor.execute(
        "INSERT INTO inventory.import_report (kind, finished, source_kind, source_url, source_version,"
        " source_cert_sha256, source_file_sha256, vendors, filaments, spools, difference, fields, settings, anomalies,"
        " printers, printers_pending, notes) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (report["kind"], report["finished"], identity["kind"], identity["url"], identity["version"],
         identity["cert_sha256"], identity["file_sha256"], counts["vendors"], counts["filaments"], counts["spools"],
         report["difference"], *(json.dumps(report[name]) for name in _JSON)))


def newest(cursor) -> dict | None:
    """The newest report in the shape of `ImportReport.to_dict()`; `finished` comes back in UTC."""
    cursor.execute(
        "SELECT kind, finished, source_kind, source_url, source_version, source_cert_sha256, source_file_sha256,"
        " vendors, filaments, spools, difference, fields, settings, anomalies, printers, printers_pending, notes"
        " FROM inventory.import_report ORDER BY finished DESC, id DESC LIMIT 1")
    row = cursor.fetchone()
    if row is None:
        return None
    return {"kind": row[0], "finished": row[1].isoformat(),
            "identity": {"kind": row[2], "url": row[3], "version": row[4], "cert_sha256": row[5], "file_sha256": row[6]},
            "counts": {"vendors": row[7], "filaments": row[8], "spools": row[9]}, "difference": row[10],
            **dict(zip(_JSON, row[11:]))}
