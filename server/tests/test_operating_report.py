"""Operating report projections, source currency snapshots and authorized exports."""
import csv
import datetime as dt
import io
from decimal import Decimal

import pytest

from spoolwarden import audit_read, events, operating_report as reports, usage_cost


def moment(value):
    return dt.datetime.fromisoformat(value).timestamp()


def test_month_edges_removed_printers_unknowns_and_original_currency_outputs():
    now = moment("2026-12-05T18:00:00+00:00")
    start, end = reports.bounds("2026-11", "America/New_York", now)
    assert (start.utcoffset(), end.utcoffset()) == (dt.timedelta(hours=-4), dt.timedelta(hours=-5))
    base = {"id": "line", "at": "2026-11-01T04:00:00Z", "print_id": "run", "grams": 100,
            "price_amount": 19.95, "price_weight_g": 1000, "price_currency": "USD", "price_source": "spool"}
    rows = [("a", "Removed printer", base), ("a", "Removed printer", base),
            ("a", "Removed printer", {**base, "id": "eur", "price_currency": "EUR", "price_amount": 20}),
            ("b", "Removed printer", {**base, "grams": None}),
            ("a", "Removed printer", {**base, "id": "prior", "at": "2026-11-01T03:59:59Z"}),
            ("a", "Removed printer", {**base, "id": "next", "at": "2026-12-01T05:00:00Z"}),
            ("a", "Removed printer", {**base, "id": "undo", "undone": True}),
            ("a", "Private", {**base, "id": "private", "scope": "owner", "grams": 999}),
            ("a", "Private", {**base, "id": "staff", "employee_id": "Alice", "grams": 888})]
    data = reports.project(rows, start, end, now, 2, "CAD")
    data["source"] = "report_printer_logs"
    assert (data["lines"], data["grams"], data["unpriced"], data["identified"]) == (3, 200, 1, 2)
    assert data["overhead"] == 4
    assert data["costs"] == {"USD": Decimal("1.995"), "EUR": 2}
    html_page = reports.render(data, lambda key: key)
    exported = list(csv.reader(io.StringIO(reports.render(data, lambda key: key, csv_format=True))))
    assert html_page.count("EUR 2.00, USD 2.00") == 2
    assert exported[-1] == ["report_total", "", "3", "2", "200", "1", "EUR 2.00, USD 2.00", ""]
    assert "report_unknown" in html_page and "report_price_spool" in html_page
    assert "Alice" not in html_page and "Private" not in html_page
    assert len([row for row in exported if "Private" in row]) == 0


def test_snapshot_authority_and_history_are_preserved(tmp_path, monkeypatch):
    from spoolwarden.inventory_identity import ObservedSpool
    monkeypatch.setenv("FK_STATE", str(tmp_path))
    price = {"initial_weight": 1000, "price": 20}
    spool = ObservedSpool(price, "first")
    usage_cost.inventory_currency("first", "USD")
    saved = usage_cost.snapshot(spool)
    spool["price"] = 200
    usage_cost.inventory_currency("first", "EUR")
    assert usage_cost.material_cost({**saved, "grams": 100}) == ("USD", Decimal("2"))
    assert usage_cost.snapshot(spool)["price_currency"] == "EUR"
    assert "price_currency" not in usage_cost.snapshot(ObservedSpool(price, "other"))
    assert usage_cost.material_cost({"grams": 0}) is None
    assert usage_cost.material_cost({**saved, "grams": 0}) == ("USD", 0)
    assert usage_cost.snapshot({"filament": {"weight": 1000, "price": 10, "extra": {"currency": '"GBP"'}}})["price_source"] == "filament"


def test_legacy_unidentified_lines_exclude_overhead_and_empty_is_unknown():
    now = moment("2026-12-05T18:00:00+00:00")
    start, end = reports.bounds("2026-12", "UTC", now)
    empty = reports.project([], start, end, now)
    assert empty["grams"] is None and empty["costs"] == {}
    rows = [("p", "=NAME()", {"ended": now - 10, "id": "legacy", "grams": 8, "job": "reused-filename"})]
    report = reports.project(rows, start, end, now, 1, "USD")
    assert report["identified"] == 0 and report["overhead"] == 0
    report["source"] = "report_printer_logs"
    assert "'=NAME()" in reports.render(report, lambda key: key, csv_format=True)


def test_scoped_report_reads_only_authorized_usage_and_journal_undo(monkeypatch):
    now = moment("2026-12-05T18:00:00+00:00")
    start, end = reports.bounds("2026-12", "UTC", now)
    who = audit_read.caller("user", "session")
    decision = audit_read.decide(None, caller=who)
    class ScopedStore(events.PgEventStore):
        def workshop_access(self, audit, *, inventory):
            from contextlib import nullcontext
            return nullcontext()

        def workshop_rows(self, rows, audit, high, *, inventory=False):
            assert audit is decision
            return [{**row, "workshop_occurrence": float(row["data"]["ended"])} for row in rows]

        def last_id(self):
            return 3

        def read(self, cursor, limit, kinds, **opts):
            assert opts["audit"] is decision
            def item(n, kind, entry):
                from spoolwarden.events.schema import _event
                from xml.etree import ElementTree as ET
                event = ET.fromstring(f'<event id="{n}" kind="{kind}" at="2026-12-01T02:00:00Z" subject-name="Allowed">'
                                      f'<v name="entry">{entry}</v><v name="printer">allowed</v><v name="grams">50</v>'
                                      f'<v name="inventory_authority">Dataset</v><v name="spool_registered">birth</v>'
                                      f'<v name="spool">7</v><v name="ended">{moment("2026-11-30T23:55:00+00:00")}</v></event>')
                return _event(event)
            return {"next": 3, "events": [item(1, "usage.recorded", "kept"), item(2, "usage.recorded", "revoked"),
                                          item(3, "usage.undone", "revoked")]}
    monkeypatch.setattr(events, "store", ScopedStore)
    monkeypatch.setattr(events, "_is_root", lambda: False)
    def prices(days, printer, **opts):
        assert printer == "allowed"
        price = {"id": "kept", "ended": "2026-11-30T23:55:00+00:00", "grams": 50, "spool_id": 7, "inventory_authority": "Dataset", "spool_registered": "birth", "price_amount": 20, "price_weight_g": 1000, "price_currency": "USD"}
        return [("allowed", "excluded", {"id": "hidden", "grams": 999}),
                ("allowed", "excluded", price), ("other", "excluded", price),
                ("allowed", "excluded", {**price, "ended": None, "price_amount": 98}),
                ("allowed", "excluded", {**price, "ended": "2026-11-30T23:54:00+00:00", "price_amount": 99}),
                ("allowed", "excluded", {**price, "spool_registered": "different", "price_amount": 999}),
                ("allowed", "excluded", {**price, "inventory_authority": "replaced", "price_amount": 999})]
    monkeypatch.setattr(reports.analytics, "_collect_entries", prices)
    assert reports.report("2026-12", "UTC", None, now, decision=decision)["lines"] == 0
    data = reports.report("2026-11", "UTC", None, now, decision=decision)
    assert data["lines"] == 1 and data["grams"] == 50 and data["costs"] == {"USD": 1}
    assert "excluded" not in repr(data)
    # Even identical public grams and IDs cannot authorize another inventory's price,
    # or resolve competing historical evidence for one immutable source record.
    good = prices(1, "allowed")[1]
    wrong = (good[0], good[1], {**good[2], "inventory_authority": "previous"})
    for evidence in ([wrong], [good, good]):
        monkeypatch.setattr(reports.analytics, "_collect_entries", lambda *a, **kw: evidence)
        unknown = reports.report("2026-11", "UTC", None, now, decision=decision)
        assert unknown["lines"] == 1 and unknown["costs"] == {} and unknown["unpriced"] == 1
    with pytest.raises(PermissionError):
        reports.visible_usage(start, end, None, audit_read.decide(None), 5)


def test_hub_monthly_html_and_csv_have_same_totals(tmp_path, monkeypatch):
    from spoolwarden import config, modules, setup_code
    from test_setup_page import CODE, Helper, client, make
    for key in ("state", "etc"):
        path = tmp_path / key
        path.mkdir()
        monkeypatch.setenv("FK_" + key.upper(), str(path))
    cfg = config.load()
    cfg["modules"] = {key: key in modules.MODES["server"] for key in modules.MODULES}
    cfg["web"] = {**cfg["web"], "lan": ["192.0.2.0/24"]}
    config.save(cfg)
    setup_code.write(CODE)
    current = dt.datetime.now(dt.timezone.utc)
    period = current.strftime("%Y-%m")
    monkeypatch.setattr(reports.analytics, "_collect_entries", lambda *a, **kw: [
        ("p", "Printer A", {"id": "one", "at": current.isoformat(), "grams": 88.5, "print_id": "run1"})])
    http = client(make(tmp_path, Helper()))
    path = "/setup/api/analytics/report?month=" + period + "&zone=UTC"
    printable = http.get(path)
    assert printable.status_code == 200 and "<tfoot>" in printable.text and "88.5" in printable.text
    download = http.get(path + "&format=csv")
    assert download.status_code == 200 and "attachment;" in download.headers["content-disposition"]
    assert list(csv.reader(io.StringIO(download.text)))[-1][4] == "88.5"
    assert http.get(path + "&format=exe").status_code == 400
    assert http.get(path.replace("UTC", "Invalid/Timezone")).status_code == 400
