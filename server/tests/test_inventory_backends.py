"""Backend selection, compatibility and demo isolation."""
from types import SimpleNamespace

import pytest
from spoolwarden import demo, inventory_backends as backends
from spoolwarden.core import plugins
from spoolwarden.inventory_port import inventory_provider
from spoolwarden.spoolman import Spoolman, SpoolmanError


def test_default_and_unknown():
    cfg = {"spoolman_url": "http://inventory", "modules": {"server": False, "station": True}}   # a Weigh Station: no inventory settings to refuse
    assert type(backends.configured_client(cfg)) is Spoolman
    with pytest.raises(ValueError):
        backends.configured_client({**cfg, "inventory_backend": None})


def test_selected_transport(monkeypatch):
    calls = []

    def factory(url, timeout):
        assert (url, timeout) == ("http://inventory", 3)
        return lambda method, path, body: calls.append((method, path, body)) or {"id": 1}

    spec = backends.InventoryBackend("extra.transport", factory)
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda cfg: (
        SimpleNamespace(meta=SimpleNamespace(name="extra"), inventory_backends=(spec,)),))
    monkeypatch.setattr(demo, "is_on", lambda: False)
    cfg = {"spoolman_url": "http://inventory", "inventory_backend": spec.key}
    backends.validate_selection(cfg)
    client = backends.configured_client(cfg, timeout=3)
    assert inventory_provider(client).get_spool(1) == {"id": 1}
    assert calls == [("GET", "spool/1", None)]
    assert client.base_url == cfg["spoolman_url"]
    monkeypatch.setattr(demo, "is_on", lambda: True)
    monkeypatch.setattr(client, "_demo", lambda *args: {"demo": True})
    assert client.get("spool") == {"demo": True}
    assert len(calls) == 1


def test_disabled_backend_never_falls_back(monkeypatch):
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda cfg: ())
    cfg = {"spoolman_url": "http://inventory", "inventory_backend": "extra.transport"}
    with pytest.raises(ValueError):
        backends.validate_selection(cfg)
    with pytest.raises(ValueError):
        backends.configured_client(cfg)


def test_report_queries_the_selected_inventory_service(monkeypatch):
    from spoolwarden import report, updates

    version = {"version": "2.1.0"}
    spec = backends.InventoryBackend("extra.transport", lambda url, timeout: lambda *args: version)
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda cfg: (
        SimpleNamespace(meta=SimpleNamespace(name="extra"), inventory_backends=(spec,)),))
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(updates, "version_text", lambda: "")
    cfg = {"spoolman_url": "http://inventory", "inventory_backend": spec.key}
    assert "Inventory service: 2.1.0" in report._versions_section(cfg)
    version["version"] = "2.1.0 private metadata"
    assert "private metadata" not in str(report._versions_section(cfg))


def test_transport_errors_are_sanitized(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)

    def broken(*args):
        raise RuntimeError("private credential")

    client = backends.CompatibleClient("http://inventory", 2, broken)
    with pytest.raises(SpoolmanError, match="^spoolman_unreachable$"):
        client.get("spool")


@pytest.mark.parametrize("method, unsure", [("POST", True), ("PATCH", True), ("DELETE", True), ("GET", False)])
def test_a_transport_that_raises_after_a_write_leaves_the_result_unknown(monkeypatch, method, unsure):
    from spoolwarden.inventory_client import InventoryError
    monkeypatch.setattr(demo, "is_on", lambda: False)

    def broken(*args):
        raise TimeoutError("private credential")

    client = backends.CompatibleClient("http://inventory", 2, broken)
    with pytest.raises(InventoryError, match="_unreachable$") as lost:
        client._request(method, "spool/1", {"x": 1} if method != "GET" else None)
    assert lost.value.unsure is unsure and lost.value.status is None


@pytest.mark.parametrize("status", [None, 200], ids=["no answer", "broken answer"])
def test_a_save_without_a_known_result_is_reported_as_uncertain(monkeypatch, status):
    from spoolwarden.inventory import admin
    from spoolwarden.inventory_client import InventoryError
    monkeypatch.setattr(demo, "is_on", lambda: False)

    def transport(method, path, body=None):
        if method == "GET":
            return [{"key": "dryer", "name": "Dryer"}]
        raise InventoryError("private text", status=status, unsure=True)

    client = backends.CompatibleClient("http://inventory", 2, transport)
    with pytest.raises(admin.Refused) as refused:
        admin.set_field(client, "spool", "dryer", {"name": "Drying box"})
    assert refused.value.code == "save_uncertain" and "private text" not in str(refused.value)


def test_builtin_cannot_be_replaced():
    with pytest.raises(ValueError):
        backends.build_registry((backends.InventoryBackend("spoolman", lambda *args: None),))


def test_compatible_csv_transport_does_not_connect_in_demo(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    calls = []
    client = backends.CompatibleClient("http://inventory", 2, lambda *a: None,
                                       lambda url, timeout, kind: calls.append((url, timeout, kind)) or b"id,name")
    assert client.export_csv("spools") == b"id,name"
    assert calls == [("http://inventory", 2, "spools")]
    monkeypatch.setattr(demo, "is_on", lambda: True)
    with pytest.raises(SpoolmanError):
        client.export_csv("spools")
    assert len(calls) == 1


# ---------- native is the only backend; the fail-closed states of plan 2.5 and 2.7 ----------

NATIVE = {"inventory_backend": "native", "spoolman_url": backends.NATIVE_URL, "inventory_url": backends.NATIVE_URL,
          "modules": {"server": True}}  # a committed native config
OLD = {"inventory_backend": "spoolman", "modules": {"server": True, "spoolman": True}}  # a 0.7.x config on Spoolman
RETIRE = ("retire_spoolman", "spoolman.service")  # the apply action that removes the old program and unit this installer made
POLICY = {"bind": "0.0.0.0", "clients": ["192.168.1.20"]}  # the listener policy a native config may carry


def _units(monkeypatch, **state):
    """Pretend systemd says `state` (unit name to enabled or not); an unnamed unit counts as enabled."""
    monkeypatch.setattr(backends, "_unit_enabled", lambda unit: state.get(unit, True))


def test_unit_states_are_not_read_when_service_checks_are_switched_off(monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setattr(backends.subprocess, "run", lambda *a, **k: pytest.fail("systemctl was asked"))
    assert backends._unit_enabled(backends.NATIVE_UNIT) is None
    assert backends.fail_closed({**NATIVE, "native_moonraker": POLICY}) is None


@pytest.mark.parametrize("native, listener, case", [
    ("disabled", "enabled", "native_off"), ("enabled", "disabled", "listener_off"), ("masked", "enabled", "native_off"),
    ("enabled", "enabled", None), ("static", "enabled-runtime", None),
])
def test_on_a_real_hub_a_unit_that_is_off_still_fails_closed(monkeypatch, native, listener, case):
    from spoolwarden.apply import systemd_units
    from spoolwarden.moonraker_takeover import UNIT as LISTENER

    monkeypatch.setattr(systemd_units, "_no_systemd", lambda: False)       # the switch is unset, as on a real Hub
    real_isdir = backends.os.path.isdir
    monkeypatch.setattr(backends.os.path, "isdir", lambda p: p == "/run/systemd/system" or real_isdir(p))
    answers = {backends.NATIVE_UNIT: native, LISTENER: listener}
    asked = []

    def systemctl(cmd, **kw):
        assert cmd[:2] == ["systemctl", "is-enabled"]
        asked.append(cmd[2])
        return SimpleNamespace(stdout=answers[cmd[2]] + "\n", returncode=0 if answers[cmd[2]] != "disabled" else 1)

    monkeypatch.setattr(backends.subprocess, "run", systemctl)
    found = backends.fail_closed({**NATIVE, "native_moonraker": POLICY})
    assert (found.case if found else None) == case
    assert asked[0] == backends.NATIVE_UNIT


def test_the_recovery_line_is_exactly_the_documented_text():
    assert backends.RECOVERY_LINE == (
        "This Hub has the 0.8 program, but its settings still name Spoolman. Go back to 0.7.7 with: "
        "curl -fsSL https://github.com/thompsonfabco/Spoolwarden/releases/download/v0.7.7/get.sh | "
        "sudo bash -s -- --version 0.7.7 ; then run the update again with --migrate.")
    assert backends.REPAIR_LINE == "sudo spoolwarden modules apply"


@pytest.mark.parametrize("cfg", [OLD, {"modules": {"server": True, "spoolman": True}}, {"inventory_backend": "spoolman"},
                                 dict(modules={"server": True}, **{"spoolman_url": "http://sm.example.lan:7912"}),
                                 {"modules": {"server": True}, "inventory_url": backends.NATIVE_URL}])   # no backend with the Hub on: a 0.7.x file, whatever the address
def test_a_legacy_config_is_refused_by_selection_and_client(cfg):
    assert backends.names_spoolman(cfg)
    with pytest.raises(ValueError, match="0.8 program"):
        backends.validate_selection(cfg)
    if cfg.get("inventory_backend") or cfg["modules"].get("spoolman"):
        with pytest.raises(ValueError, match="0.8 program"):
            backends.configured_client({**NATIVE, **cfg})


@pytest.mark.parametrize("cfg", [{}, NATIVE, {**NATIVE, "modules": {"server": True, "spoolman": False}}])
def test_settings_that_name_no_old_inventory(cfg):
    assert not backends.names_spoolman(cfg)


def test_fail_closed_is_none_when_all_is_well(monkeypatch):
    _units(monkeypatch)
    assert backends.fail_closed(NATIVE) is None
    assert backends.fail_closed({**NATIVE, "native_moonraker": POLICY}) is None
    assert backends.fail_closed({}) is None


def test_fail_closed_legacy_config_names_the_recovery_line(monkeypatch):
    _units(monkeypatch)
    got = backends.fail_closed(OLD)
    assert (got.case, got.fix) == ("spoolman_config", backends.RECOVERY_LINE) and got.text.endswith(".")


def test_fail_closed_native_off_and_listener_off(monkeypatch):
    _units(monkeypatch, **{backends.NATIVE_UNIT: False})
    got = backends.fail_closed(NATIVE)
    assert (got.case, got.fix) == ("native_off", backends.REPAIR_LINE)
    from spoolwarden.moonraker_takeover import UNIT
    _units(monkeypatch, **{UNIT: False})
    assert backends.fail_closed(NATIVE) is None                    # no policy in the settings: nothing to arm
    got = backends.fail_closed({**NATIVE, "native_moonraker": POLICY})
    assert (got.case, got.fix) == ("listener_off", backends.REPAIR_LINE)


def test_fail_closed_reads_no_unit_state_when_systemd_cannot_be_asked(monkeypatch):
    monkeypatch.setattr(backends.os.path, "isdir", lambda path: False)
    assert backends.fail_closed(NATIVE) is None


# The power-cut table of plan 2.5, rows 2 to 5: what status names and what `modules apply` does.

def test_cut_after_step_2_and_3_apply_refuses_and_prints_the_line(monkeypatch):
    """Config still on the old inventory (its program disabled, or a store already renamed in): 0.8 cannot repair it."""
    from spoolwarden import apply, modules

    _units(monkeypatch, **{backends.NATIVE_UNIT: False})
    with pytest.raises(modules.ModuleError) as err:
        apply.plan(OLD)
    assert str(err.value) == backends.RECOVERY_LINE
    assert backends.fail_closed(OLD).case == "spoolman_config"


def test_cut_after_step_4_status_names_it_and_apply_enables_native_retires_the_old_one_and_arms_the_listener(monkeypatch):
    from spoolwarden import apply
    from spoolwarden import moonraker_takeover as takeover

    cfg = {**NATIVE, "native_moonraker": POLICY}
    _units(monkeypatch, **{backends.NATIVE_UNIT: False, takeover.UNIT: False})
    assert backends.fail_closed(cfg).case == "native_off"
    kinds = [(a.kind, a.arg) for a in apply.plan(cfg)]
    at = {k: kinds.index(k) for k in (("enable", backends.NATIVE_UNIT), RETIRE, ("enable", takeover.UNIT))}
    assert at[("enable", backends.NATIVE_UNIT)] < at[RETIRE] < at[("enable", takeover.UNIT)]
    armed = [a for a in apply.plan(cfg) if a.kind == "install_file" and a.arg[0] == str(takeover.POLICY)]
    assert armed and '"armed": true' in armed[-1].arg[1]           # the last write of the policy arms it
    assert ("wait_http", backends.NATIVE_URL + "/api/v1/info") in kinds


def test_cut_during_step_5_native_up_listener_not(monkeypatch):
    from spoolwarden import apply
    from spoolwarden import moonraker_takeover as takeover

    cfg = {**NATIVE, "native_moonraker": POLICY}
    _units(monkeypatch, **{takeover.UNIT: False})
    assert backends.fail_closed(cfg).case == "listener_off"
    assert ("enable", takeover.UNIT) in [(a.kind, a.arg) for a in apply.plan(cfg)]


def test_the_plan_makes_both_files_before_the_unit_exists_and_leases_nothing():
    from spoolwarden import apply

    kinds = [a.kind for a in apply.plan(NATIVE)]
    assert kinds.index("native_init") < kinds.index("native_meta_init") < kinds.index("install_unit")
    meta = next(a.arg for a in apply.plan(NATIVE) if a.kind == "native_meta_init")
    assert meta.endswith("inventory-meta.db")
