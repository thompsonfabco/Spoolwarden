"""Scoped usage reconciliation and sealed tasks."""
from .. import jsonb


def authority(tx):
    tx.cur.execute("SELECT * FROM api.production_usage_authority()")
    return tx.cur.fetchone()


def ingest(tx, printer, generation, epoch, enrollment, family, evidence):
    tx.cur.execute("SELECT api.production_import_usage(%s,%s,%s,%s,%s,%s)",
                   (printer, generation, epoch, enrollment, family, jsonb(evidence)))
    return tx.cur.fetchone()[0]


def page(tx, after, limit):
    tx.cur.execute("SELECT ctx.production_usage_page(%s,%s)", (after, limit))
    return tx.cur.fetchone()[0]


def resolve(tx, evidence, attempt, reason):
    tx.cur.execute("SELECT api.production_review_usage(%s,%s,%s)", (evidence, attempt, reason))
    return {"outcome": tx.cur.fetchone()[0]}
