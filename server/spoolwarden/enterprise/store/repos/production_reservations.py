"""Typed reservation operations on verified user or sealed inventory task transactions."""
from .. import jsonb


def plan(tx, plate, printer, qualification, approval, attempt, revision):
    tx.cur.execute("SELECT api.production_assignment_plan(%s,%s,%s,%s,%s,%s)",
                   (plate,printer,qualification,approval,attempt,revision))
    return tx.cur.fetchone()[0]


def sample(tx, authority, generation, spool, marker, started, revision, stock):
    tx.cur.execute("SELECT api.production_observe_stock(%s,%s,%s,%s,%s,%s,%s)",
                   (authority,generation,spool,marker,started,revision,jsonb(stock)))
    return tx.cur.fetchone()[0]


def assign(tx, plate, printer, qualification, approval, attempt, revision, discovery, epoch, sources):
    tx.cur.execute("SELECT api.production_assign_plate(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                   (plate,printer,qualification,approval,attempt,revision,discovery["review"],discovery["circuit"],
                    discovery["circuit_revision"],epoch,jsonb(sources)))
    return tx.cur.fetchone()[0]


def unassign(tx, plate, attempt, revision, reason):
    tx.cur.execute("SELECT api.production_unassign_plate(%s,%s,%s,%s)",(plate,attempt,revision,reason))
    return tx.cur.fetchone()[0]


def page(tx, after=None, limit=50):
    tx.cur.execute("SELECT ctx.production_reservations(%s,%s)",(after,limit))
    return tx.cur.fetchone()[0]


def commitments(authority):
    """(spool number, registration mark, reserved grams, uncertain count) of each spool of one inventory with filament
    reserved for print jobs. Totals only."""
    from .. import get
    with get("service").read.task("status") as tx:
        tx.cur.execute("SET LOCAL statement_timeout = '3s'")
        tx.cur.execute("SELECT spool_id,registration_marker,outstanding_g,uncertain_count "
                       "FROM ctx.production_commitments(%s)", (authority,))
        return tx.cur.fetchall()
