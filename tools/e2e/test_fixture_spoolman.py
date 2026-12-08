"""The fixture Spoolman and the import scenarios' refusal rule, without a host (the scenarios need a disposable VM)."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]      # the checkout
E2E = ROOT / "tools" / "e2e"                    # the harness folder


def _load(name: str):
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        return importlib.import_module(name)
    except Exception as e:  # noqa: BLE001 - a Linux-only import on this machine
        pytest.skip(f"{name} does not load here ({type(e).__name__}: {e})")


def test_the_fixture_is_the_pinned_release():
    fx = _load("tools.e2e.fixture_spoolman")
    assert fx.FIXTURE_VERSION == "v0.27.0" and len(fx.FIXTURE_SHA256) == 64
    assert fx.FIXTURE_ZIP_URL == "https://github.com/Donkie/Spoolman/releases/download/v0.27.0/spoolman.zip"
    old = ROOT / "install" / "spoolman.sh"      # the legacy installer holds the same pin until NI-4 deletes it
    if old.is_file():
        text = old.read_text(encoding="utf-8")
        assert f"SPOOLMAN_SHA256={fx.FIXTURE_SHA256}" in text and "SPOOLMAN_VERSION=v0.27.0" in text


def test_the_fixture_has_its_own_names_and_listens_on_one_address_only():
    fx = _load("tools.e2e.fixture_spoolman")
    for path in (fx.OPT, fx.DATA, fx.UNIT):
        assert "fk-e2e-spoolman" in str(path)
    assert fx.PORT not in (7912, 7913)
    for bind in ("127.0.0.1", "192.0.2.7"):
        text = fx.unit_text(bind)
        assert f"SPOOLMAN_HOST={bind}" in text and f"--host {bind} --port {fx.PORT}" in text
        assert "@NAME@" not in text and "@BIND@" not in text and "@PORT@" not in text
    assert fx.url_for("192.0.2.7") == f"http://192.0.2.7:{fx.PORT}"


def test_the_fixture_install_never_keeps_a_pip_cache():
    text = (E2E / "fixture_spoolman.py").read_text(encoding="utf-8")
    assert text.count("--no-cache-dir") >= 2


def test_run_sh_removes_the_fixture_first_in_its_exit_trap_and_checks_for_it():
    run = (E2E / "run.sh").read_text(encoding="utf-8")
    assert "trap cleanup EXIT" in run
    body = run.split("cleanup() {", 1)[1]
    assert body.index("remove_fixture_spoolman") < body.index("uninstall")
    assert run.count("/opt/fk-e2e-spoolman") >= 3 and "SPOOLWARDEN_E2E_REVERT_CMD" in run


def test_snapshot_differences_name_the_record_and_field():
    fx = _load("tools.e2e.fixture_spoolman")
    base = {"vendors": {1: {"name": "A"}}, "filaments": {}, "spools": {3: {"used_weight": 1, "archived": False}},
            "fields": {}, "currency": "EUR"}
    assert fx.differences(base, base) == []
    changed = {**base, "spools": {3: {"used_weight": 6, "archived": False}}}
    assert fx.differences(base, changed) == [("spools", 3, "used_weight")]
    assert fx.differences(base, {**base, "currency": "USD"}) == [("currency", "", "*")]
    assert fx.differences(base, {**base, "spools": {}}) == [("spools", 3, "*")]
    assert json.dumps(changed, sort_keys=True) != json.dumps(base, sort_keys=True)


@pytest.mark.parametrize("code,out,reasons,expected", [
    (1, "import stopped: the source changed during the capture", (r"differ|chang",), True),
    (2, "usage: spoolwarden inventory import ...\nunrecognized arguments: --trust-cert", (r"certificate|fingerprint",), False),
    (2, "the certificate fingerprint is not trusted", (r"fingerprint",), False),          # exit 2 is never a refusal
    (1, "usage: spoolwarden: error: unrecognized arguments: --import-anyway", (r"differ",), False),
    (1, "something else failed", (r"fingerprint",), False),
    (0, "the certificate fingerprint matched", (r"fingerprint",), False),
])
def test_a_refusal_needs_exit_1_a_reason_and_no_usage_error(code, out, reasons, expected):
    imp = _load("tools.e2e.scenarios_import")
    ok, _ = imp.refusal(SimpleNamespace(returncode=code, stdout=out, stderr=""), *reasons)
    assert ok is expected
