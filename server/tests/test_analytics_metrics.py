"""Monthly analytics extension integration and missing-data semantics."""
from types import SimpleNamespace

import pytest
from spoolwarden import analytics, analytics_metrics as metrics
from spoolwarden.core import plugins


def test_series_missing_and_zero():
    spec = metrics.MonthlyMetric("power.energy", "Wh", lambda months, printer, now: {months[0]: 0})
    row = metrics.collect(metrics.build_registry((spec,)), ("2026-01", "2026-02"), "p", 0)["power.energy"]
    assert row["available"]
    assert [v["value"] for v in row["series"]] == [0, None]


def test_fault_isolated():
    bad = metrics.MonthlyMetric("bad", "W", lambda *args: {"2026-01": float("nan")})
    good = metrics.MonthlyMetric("good", "W", lambda *args: {"2026-01": 12})
    rows = metrics.collect(metrics.build_registry((bad, good)), ("2026-01",), None, 0)
    assert not rows["bad"]["available"]
    assert rows["good"]["series"][0]["value"] == 12


def test_duplicate_rejected():
    spec = metrics.MonthlyMetric("energy", "Wh", lambda *args: {})
    with pytest.raises(ValueError):
        metrics.build_registry((spec, spec))


def test_production_analytics_view(monkeypatch):
    def read(months, printer, now):
        assert printer == "p"
        return {months[0]: 25}

    spec = metrics.MonthlyMetric("energy", "Wh", read)
    monkeypatch.setattr(plugins, "enabled_trusted_plugins",
                        lambda: (SimpleNamespace(monthly_metrics=(spec,)),))
    monkeypatch.setattr(analytics, "_collect_entries", lambda *args: [])
    monkeypatch.setattr(analytics, "_spools_finished_in_month", lambda month: 0)
    result = analytics.view(1, "p", sm=object(), now=1767225600)
    assert result["metrics"]["energy"]["series"] == [{"month": "2026-01", "value": 25}]
