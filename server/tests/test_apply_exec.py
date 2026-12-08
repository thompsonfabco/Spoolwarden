"""Apply executor (spec section 4): actions -> commands, run through a fake `run`, files under tmp_path."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from spoolwarden import apply, cli, config, modules, secret_input
from spoolwarden.apply import Action
from spoolwarden.apply import executor as apply_executor, station_sync as apply_station_sync, systemd_units as apply_systemd_units
from spoolwarden.inventory_backends import NATIVE_URL, RECOVERY_LINE
from step_lines import sentences

INSTALL = Path(__file__).resolve().parents[2] / "install"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc-fk"))
    monkeypatch.setenv("FK_OPT", str(tmp_path / "opt"))
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    monkeypatch.setattr(apply_executor.time, "sleep", lambda s: None)
    return tmp_path


class Recorder:
    """Fake `run`: records commands; a command whose text contains a key of `fail` raises."""

    def __init__(self, fail=(), fail_at=None):
        self.calls: list[list[str]] = []
        self.fail = tuple(fail)
        self.fail_at = fail_at

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        text = " ".join(cmd)
        if len(self.calls) == self.fail_at or any(f in text for f in self.fail):
            raise subprocess.CalledProcessError(1, cmd)

    def texts(self):
        return [" ".join(c) for c in self.calls]


def _res(tmp_path):
    res = tmp_path / "res"
    (res / "systemd").mkdir(parents=True)
    (res / "avahi").mkdir()
    for u in ("filament-kit.service", "filament-kit-backup.timer", "filament-kit-station.service"):
        (res / "systemd" / u).write_text(f"[Unit]\nDescription={u}\n", encoding="utf-8")
    (res / "avahi" / "filament-kit.service").write_text("<port>8710</port>\n", encoding="utf-8")
    return res


def test_execute_runs_in_order_and_stops_on_failure(tmp_path, capsys):
    run = Recorder(fail_at=3)
    acts = [Action("daemon_reload"), Action("enable", "a.service"), Action("enable", "b.timer")]
    with pytest.raises(apply.ApplyError):
        apply.execute(acts, run=run, resources=_res(tmp_path), root=tmp_path / "root")
    assert run.texts() == ["systemctl daemon-reload", "systemctl enable a.service", "systemctl restart a.service"]
    out = capsys.readouterr().out
    assert "FAIL enable a.service" in out
    assert "fix:" in out


def test_install_file_writes_with_mode(tmp_path, monkeypatch):
    modes = {}
    real_chmod = os.chmod
    monkeypatch.setattr(apply_systemd_units.os, "chmod", lambda p, m: (modes.__setitem__(str(p), m), real_chmod(p, m)))
    run = Recorder()
    root = tmp_path / "root"
    apply.execute([Action("install_file", (apply.DROPIN, "[Service]\nX=1\n", "0644", "root:root"))],
                  run=run, resources=_res(tmp_path), root=root)
    dest = root / apply.DROPIN.lstrip("/")
    assert dest.read_text(encoding="utf-8") == "[Service]\nX=1\n"
    assert modes[str(dest)] == 0o644
    if os.name != "nt":
        assert dest.stat().st_mode & 0o777 == 0o644
    assert ["chown", "root:root", str(dest)] in run.calls


def test_no_systemd_prints_instead_of_running(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    run = Recorder()
    acts = [Action("apt", "unzip"), Action("enable", "x.service"), Action("udev_reload"),
            Action("wait_http", NATIVE_URL + "/api/v1/info")]
    apply.execute(acts, run=run, resources=_res(tmp_path), root=tmp_path / "root")
    assert run.calls == []
    out = capsys.readouterr().out
    assert "apt-get -o DPkg::Lock::Timeout=300 install -y -q unzip" in out
    assert "systemctl enable x.service" in out
    assert "udevadm control --reload" in out


def test_apt_batched_once(tmp_path):
    run = Recorder()
    apply.execute([Action("apt", "unzip"), Action("apt", "ffmpeg"), Action("daemon_reload")],
                  run=run, resources=_res(tmp_path), root=tmp_path)
    assert run.texts() == ["apt-get -o DPkg::Lock::Timeout=300 install -y -q unzip ffmpeg", "systemctl daemon-reload"]


def test_apt_lean_is_its_own_install_without_recommends(tmp_path):
    run = Recorder()
    apply.execute([Action("apt", "unzip"), Action("apt_lean", "espeak-ng"), Action("apt_lean", "ffmpeg"),
                   Action("daemon_reload")], run=run, resources=_res(tmp_path), root=tmp_path)
    assert run.texts() == [
        "apt-get -o DPkg::Lock::Timeout=300 install -y -q unzip",
        "apt-get -o DPkg::Lock::Timeout=300 install -y -q --no-install-recommends espeak-ng ffmpeg",
        "systemctl daemon-reload"]


def test_enable_kinds(tmp_path):
    run = Recorder()
    apply.execute([Action("enable", "a.timer"), Action("enable", "b.path")],
                  run=run, resources=_res(tmp_path), root=tmp_path)
    assert run.texts() == ["systemctl enable a.timer", "systemctl start a.timer",
                           "systemctl enable b.path", "systemctl restart b.path"]


def test_retire_spoolman_removes_only_the_managed_program_and_keeps_its_data(tmp_path, capsys):
    root = tmp_path / "root"
    unit = root / "etc/systemd/system/spoolman.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Unit]\nDescription=My own inventory\n")
    (root / "opt/spoolman").mkdir(parents=True)  # no marker: not this installer's
    data = root / "var/lib/spoolman"
    data.mkdir(parents=True)
    (data / "spoolman.db").write_text("rows")
    res, run = _res(tmp_path), Recorder()
    action = Action("retire_spoolman", "spoolman.service")
    apply.execute([action], run=run, resources=res, root=root)
    assert run.calls == [] and unit.exists() and (root / "opt/spoolman").exists()
    assert "Retained the independently installed Spoolman service." in capsys.readouterr().out
    (root / "opt/spoolman/.fk-installed").write_text("")  # the marker is the proof
    apply.execute([action], run=run, resources=res, root=root)
    assert run.texts() == ["systemctl disable --now spoolman.service", "systemctl daemon-reload"]
    assert not unit.exists() and not (root / "opt/spoolman").exists()
    assert (data / "spoolman.db").read_text() == "rows"  # the data stays (D16)


def test_disable_missing_unit_runs_nothing(tmp_path):
    # final review: systemd prints "Failed to disable unit ... does not exist" on every server-mode apply
    run = Recorder()
    apply.execute([Action("disable", "gone.service"), Action("daemon_reload")],
                  run=run, resources=_res(tmp_path), root=tmp_path)
    assert run.texts() == ["systemctl daemon-reload"]


def test_disable_present_unit_runs_and_failure_is_harmless(tmp_path):
    unit = tmp_path / "etc/systemd/system/old.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Unit]\n", encoding="utf-8")
    run = Recorder(fail=("disable",))
    apply.execute([Action("disable", "old.service"), Action("daemon_reload")],
                  run=run, resources=_res(tmp_path), root=tmp_path)
    assert run.texts() == ["systemctl disable --now old.service", "systemctl daemon-reload"]


def test_user_created_only_when_missing(tmp_path):
    run = Recorder(fail=("id -u filament-kit-station",))
    apply.execute([Action("user", "spoolwarden-inventory"), Action("user", ("filament-kit-station", "dialout,audio"))],
                  run=run, resources=_res(tmp_path), root=tmp_path)
    assert run.texts() == [
        "id -u spoolwarden-inventory",
        "id -u filament-kit-station",
        "useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin"
        " --groups dialout,audio filament-kit-station"]


def test_probed_station_actions(tmp_path):
    # brltty not installed, ModemManager enabled
    run = Recorder(fail=("dpkg -s brltty",))
    apply.execute([Action("remove_pkg", "brltty"), Action("disable_ext", "ModemManager"), Action("mask_sleep")],
                  run=run, resources=_res(tmp_path), root=tmp_path)
    assert run.texts() == [
        "dpkg -s brltty",
        "systemctl is-enabled ModemManager",
        "systemctl disable --now ModemManager",
        "systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target"]


def test_alsa_unmute_ignores_failures(tmp_path):
    root = tmp_path / "root"
    (root / "proc" / "asound").mkdir(parents=True)
    (root / "proc" / "asound" / "cards").write_text(
        " 0 [PCH            ]: HDA-Intel - HDA Intel PCH\n                      HDA Intel PCH at 0xf\n"
        " 1 [Device         ]: USB-Audio - USB Audio Device\n", encoding="utf-8")
    run = Recorder(fail=("amixer",))
    apply.execute([Action("alsa_unmute")], run=run, resources=_res(tmp_path), root=root)
    texts = run.texts()
    assert "amixer -q -c 0 sset Master 80% unmute" in texts
    assert "amixer -q -c 1 sset PCM 80% unmute" in texts
    assert len([t for t in texts if t.startswith("amixer")]) == 8
    assert texts[-1] == "alsactl store"


def test_install_unit_copies_resource(tmp_path):
    root = tmp_path / "root"
    apply.execute([Action("install_unit", "filament-kit-backup.timer")],
                  run=Recorder(), resources=_res(tmp_path), root=root)
    dest = root / "etc/systemd/system/filament-kit-backup.timer"
    assert dest.read_text(encoding="utf-8") == "[Unit]\nDescription=filament-kit-backup.timer\n"


def test_wait_http_gives_up_with_fix(tmp_path, monkeypatch, capsys):
    tries = []
    monkeypatch.setattr(apply_executor, "_http_ok", lambda url: tries.append(url) or False)
    with pytest.raises(apply.ApplyError):
        apply.execute([Action("wait_http", NATIVE_URL + "/api/v1/info")], run=Recorder(),
                      resources=_res(tmp_path), root=tmp_path)
    assert len(tries) == 90
    out = capsys.readouterr().out
    assert "FAIL" in out and "journalctl -b" in out


def test_first_build_never_fatal(tmp_path):
    run = Recorder(fail=("profiles build",))
    apply.execute([Action("first_build"), Action("daemon_reload")],
                  run=run, resources=_res(tmp_path), root=tmp_path)
    assert run.texts() == ["/usr/local/bin/spoolwarden profiles build", "systemctl daemon-reload"]


def test_ensure_fields_through_wrapper(tmp_path):
    run = Recorder()
    apply.execute([Action("ensure_fields")], run=run, resources=_res(tmp_path), root=tmp_path)
    assert run.texts() == ["/usr/local/bin/spoolwarden ensure-fields"]


def test_server_setup_no_tty_writes_avahi_and_cert(tmp_path, monkeypatch):
    certs = []
    monkeypatch.setattr(cli, "cmd_cert", lambda: certs.append(1) or 0)
    monkeypatch.setattr(apply, "_tty", lambda: False)
    config.paths().etc.mkdir(parents=True)
    (config.paths().etc / "config.json").write_text(json.dumps({"port": 9000}), encoding="utf-8")
    root = tmp_path / "root"
    run = Recorder()
    apply.execute([Action("server_setup", "key")], run=run, resources=_res(tmp_path), root=root)
    assert certs == [1]
    avahi = root / "etc/avahi/services/filament-kit.service"
    assert avahi.read_text(encoding="utf-8") == "<port>9000</port>\n"
    texts = run.texts()
    assert "systemctl enable --now avahi-daemon" in texts
    assert "systemctl reload avahi-daemon" in texts
    # no TTY: nothing asked; the default name is saved so a later TTY apply asks no first-run questions
    raw = json.loads((config.paths().etc / "config.json").read_text(encoding="utf-8"))
    assert raw["server_name"] == apply_executor.socket.gethostname()
    assert raw["port"] == 9000
    assert not (config.paths().etc / "anthropic_key").exists()


def test_server_setup_first_run_questions_on_tty(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "cmd_cert", lambda: 0)
    monkeypatch.setattr(apply, "_tty", lambda: True)
    answers = iter(["Workshop\n", "y\n"])
    monkeypatch.setattr(apply_executor.sys, "stdin", type("S", (), {"readline": lambda self: next(answers)})())
    keys = []
    monkeypatch.setattr(secret_input, "ask", lambda prompt: keys.append(prompt) or "")
    apply.execute([Action("server_setup", "")], run=Recorder(), resources=_res(tmp_path), root=tmp_path / "r")
    raw = json.loads((config.paths().etc / "config.json").read_text(encoding="utf-8"))
    assert raw["server_name"] == "Workshop"
    assert keys == []  # arg "" (ai_intake off): never asks for the key


def test_server_setup_key_question_only_when_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "cmd_cert", lambda: 0)
    monkeypatch.setattr(apply, "_tty", lambda: True)
    config.paths().etc.mkdir(parents=True)
    (config.paths().etc / "config.json").write_text(json.dumps({"server_name": "x"}), encoding="utf-8")
    monkeypatch.setattr(secret_input, "ask", lambda prompt: "sk-test")
    res = _res(tmp_path)
    apply.execute([Action("server_setup", "key")], run=Recorder(), resources=res, root=tmp_path / "r")
    assert (config.paths().etc / "anthropic_key").read_text(encoding="utf-8").strip() == "sk-test"
    asked = []
    monkeypatch.setattr(secret_input, "ask", lambda prompt: asked.append(1) or "other")
    apply.execute([Action("server_setup", "key")], run=Recorder(), resources=res, root=tmp_path / "r")
    assert asked == []


class _Terminal:
    """Standard input that is a terminal and answers nothing: asking on it is a failure."""

    def isatty(self):
        return True

    def readline(self, *a):
        pytest.fail("asked")


def test_nothing_is_asked_under_json_at_a_terminal(tmp_path, monkeypatch, capsys):
    from spoolwarden import output, setup_code
    monkeypatch.setattr(cli, "cmd_cert", lambda: 0)
    monkeypatch.setattr(apply, "_tty", lambda: True)
    monkeypatch.setattr(apply_executor.sys, "stdin", _Terminal())
    monkeypatch.setattr(secret_input, "ask", lambda prompt: pytest.fail("asked"))
    output.configure(json=True)
    try:
        apply.execute([Action("server_setup", "key")], run=Recorder(), resources=_res(tmp_path), root=tmp_path / "r")
        raw = json.loads((config.paths().etc / "config.json").read_text(encoding="utf-8"))
        assert raw["server_name"] == apply_executor.socket.gethostname()        # the default, as with no terminal
        app = config.paths().opt / "app"
        app.mkdir(parents=True)
        (app / "filament-kit.apk").write_bytes(b"x")
        monkeypatch.setattr(apply_executor, "_wait_for_server", lambda port: None)
        monkeypatch.setattr(setup_code, "read", lambda: "123456789012")
        apply.finish(config.load(), run=Recorder())
        apply_executor._setup_line(config.load())
    finally:
        output.reset()
    out = capsys.readouterr().out
    assert "Press Enter" not in out and "Pair a phone at a terminal" in out and "setup code:" not in out


def test_a_question_of_the_apply_is_shown_with_quiet(monkeypatch, capsys):
    from spoolwarden import output
    monkeypatch.setattr(apply_executor.sys, "stdin", type("S", (), {"readline": lambda self: "s\n"})())
    output.configure(quiet=True)
    try:
        with output.muted():
            print("dropped")
            assert apply_executor._ask("Press Enter to go on ") == "s"
    finally:
        output.reset()
    assert capsys.readouterr().out == "Press Enter to go on "


def test_station_off_notice_once(tmp_path, capsys):
    root = tmp_path / "root"
    rule = root / apply_systemd_units.UDEV_RULE.lstrip("/")
    rule.parent.mkdir(parents=True)
    rule.write_text("x", encoding="utf-8")
    acts = [Action("disable", apply_systemd_units.STATION_UNIT), Action("daemon_reload")]
    apply.execute(acts, run=Recorder(), resources=_res(tmp_path), root=root)
    out = capsys.readouterr().out
    assert out.count("left as they are") == 1
    assert "brltty" in out and "ModemManager" in out


def test_remove_file_unlinks_only_an_existing_file(tmp_path):
    root = tmp_path / "root"
    old = root / apply_systemd_units.OLD_UDEV_RULE.lstrip("/")
    old.parent.mkdir(parents=True)
    old.write_text("x", encoding="utf-8")
    res = _res(tmp_path)
    apply.execute([Action("remove_file", apply_systemd_units.OLD_UDEV_RULE)], run=Recorder(), resources=res, root=root)
    assert not old.exists()
    apply.execute([Action("remove_file", apply_systemd_units.OLD_UDEV_RULE)], run=Recorder(), resources=res, root=root)  # none


def test_station_off_notice_for_the_old_rule_name(tmp_path, capsys):
    root = tmp_path / "root"
    rule = root / apply_systemd_units.OLD_UDEV_RULE.lstrip("/")
    rule.parent.mkdir(parents=True)
    rule.write_text("x", encoding="utf-8")
    apply.execute([Action("disable", apply_systemd_units.STATION_UNIT)], run=Recorder(), resources=_res(tmp_path), root=root)
    assert capsys.readouterr().out.count("left as they are") == 1


def test_no_station_notice_without_rule(tmp_path, capsys):
    apply.execute([Action("disable", apply_systemd_units.STATION_UNIT)], run=Recorder(),
                  resources=_res(tmp_path), root=tmp_path / "root")
    assert "left as they are" not in capsys.readouterr().out


def test_full_plan_runs_with_fakes(tmp_path, monkeypatch):
    """Every action kind the planner emits has an executor branch; the real install/ files are the resources."""
    monkeypatch.setattr(cli, "cmd_cert", lambda: 0)
    monkeypatch.setattr(apply, "_tty", lambda: False)
    monkeypatch.setattr(apply_executor, "_http_ok", lambda url: True)
    cfg = modules.set_mode(config.load(), "all-in-one")
    acts = apply.plan(cfg, resolve=lambda h: [h])
    run = Recorder()
    root = tmp_path / "root"
    apply.execute(acts, run=run, resources=INSTALL, root=root)
    texts = run.texts()
    for unit in ("filament-kit-station.service", "filament-kit-build.service", "filament-kit-inventory.service"):
        assert (root / "etc/systemd/system" / unit).exists(), unit
    assert not (root / "etc/systemd/system/spoolman.service").exists()  # no Spoolman unit is installed
    assert not any("spoolman" in t and "enable" in t for t in texts)
    assert texts.index("systemctl daemon-reload") < texts.index("systemctl enable filament-kit-inventory.service")
    assert "systemctl enable filament-kit-station.service" in texts


def test_cli_modules_units(capsys):
    assert cli.main(["modules", "units"]) == 0
    units = capsys.readouterr().out.split()
    assert "spoolman.service" not in units
    for u in ("filament-kit-moonraker-inventory.service", "filament-kit-inventory.service", "filament-kit.service", "filament-kit-build.path", "filament-kit-build.service",
              "filament-kit-library.timer", "filament-kit-library.service", "filament-kit-backup.timer",
              "filament-kit-backup.service", "filament-kit-station.service", "filament-kit-web.service",
              "filament-kit-update.timer", "filament-kit-update.service", "filament-kit-setup.socket",
              "filament-kit-setup@.service", "filament-kit-setup-job@.service",
              "filament-kit-station-pair.path", "filament-kit-station-pair.service",
              "filament-kit-egress.timer", "filament-kit-egress.service",     # Enterprise's hourly egress refresh
              "filament-kit-db-maint.timer", "filament-kit-db-maint.service",   # Enterprise's database upkeep
              "filament-kit-ldap-sync.timer", "filament-kit-ldap-sync.service"):  # Enterprise's root LDAP pass
        assert u in units
    assert len(units) == len(set(units)) == 24


def test_cli_modules_apply_dry(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setattr(cli, "cmd_cert", lambda: 0)
    monkeypatch.setattr(apply, "_tty", lambda: False)
    calls = []
    monkeypatch.setattr(apply, "execute", lambda acts, **kw: calls.append(acts))
    monkeypatch.setattr(apply, "finish", lambda cfg, **kw: None)
    assert cli.main(["modules", "apply"]) == 0
    assert calls and calls[0][-1].kind == "first_build"


def test_cli_modules_apply_invalid_config(monkeypatch, capsys):
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    config.paths().etc.mkdir(parents=True)
    (config.paths().etc / "config.json").write_text(
        json.dumps({"modules": {"server": True}, "inventory_backend": "spoolman"}), encoding="utf-8")
    assert cli.main(["modules", "apply"]) == 1
    assert " ".join(RECOVERY_LINE.split()) in " ".join(capsys.readouterr().err.split())  # the error wraps long lines


def test_prints_reach_the_output_before_each_command(tmp_path, monkeypatch):
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)  # a dry run would print instead of calling run
    # Piped to a file (install.sh > log) stdout is block-buffered; the "==>" lines must still come
    # before the output of the command they announce.
    class Buffered:
        def __init__(self):
            self.pending, self.flushed = "", ""

        def write(self, s):
            self.pending += s
            return len(s)

        def flush(self):
            self.flushed += self.pending
            self.pending = ""

    out = Buffered()
    monkeypatch.setattr(apply_executor.sys, "stdout", out)
    seen = []
    apply.execute([Action("first_build")], run=lambda cmd: seen.append(out.flushed),
                  resources=_res(tmp_path), root=tmp_path)
    assert "==> Building presets" in seen[0]


# ---------------------------------------------------------------- the job's step lines (the design, components 8.4)

def test_execute_tells_one_step_where_the_sentence_changes(tmp_path, monkeypatch):
    told = []
    acts = [Action("apt", "a"), Action("apt_lean", "b"), Action("daemon_reload"), Action("enable", "filament-kit-inventory.service"),
            Action("wait_http", NATIVE_URL + "/api/v1/info"), Action("enable", "filament-kit.service"),
            Action("enable", "filament-kit-backup.timer"), Action("enable", "filament-kit-station.service")]
    monkeypatch.setattr(apply_executor, "_http_ok", lambda url: True)
    apply.execute(acts, run=Recorder(), resources=_res(tmp_path), root=tmp_path / "root", step=told.append)
    assert told == ["Installing the packages the features need", "Writing the service files and settings",
                    "Starting native inventory", "Restarting the Hub service", "Starting the other services"]
    assert told == apply.step_names(acts)


def test_modules_apply_writes_its_steps_and_a_last_one_for_the_check(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setattr(cli, "cmd_cert", lambda: 0)
    monkeypatch.setattr(apply, "_tty", lambda: False)
    monkeypatch.setattr(apply_executor, "_http_ok", lambda url: True)
    monkeypatch.setattr(apply, "finish", lambda cfg, **kw: None)
    real, seen = apply.execute, []

    def execute(acts, **kw):
        seen.append(acts)
        real(acts, run=Recorder(), resources=INSTALL, root=tmp_path / "root", **kw)
    monkeypatch.setattr(apply, "execute", execute)
    assert cli.main(["modules", "apply", "--no-pair"]) == 0
    names = apply.step_names(seen[0])
    got = sentences(capsys.readouterr().out, len(names) + 1)
    assert got == names + ["Checking that everything answers"] and len(names) >= 3


def test_a_failed_apply_stops_at_the_step_it_was_in(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_require_root", lambda: True)
    monkeypatch.setattr(cli, "cmd_cert", lambda: 0)
    monkeypatch.setattr(apply, "_tty", lambda: False)
    real = apply.execute
    monkeypatch.setattr(apply, "execute", lambda acts, **kw: real(
        acts, run=Recorder(fail=["daemon-reload"]), resources=INSTALL, root=tmp_path / "root", **kw))
    assert cli.main(["modules", "apply", "--no-pair"]) == 1
    out = capsys.readouterr().out
    assert sentences(out, whole=False)[-1] == "Writing the service files and settings" and "Checking that" not in out


def test_server_setup_first_run_header_is_shown_with_quiet(tmp_path, monkeypatch, capsys):
    from spoolwarden import output
    monkeypatch.setattr(cli, "cmd_cert", lambda: 0)
    monkeypatch.setattr(apply, "_tty", lambda: True)
    answers = iter(["Workshop\n", "y\n"])
    monkeypatch.setattr(apply_executor.sys, "stdin", type("S", (), {"readline": lambda self: next(answers)})())
    output.configure(quiet=True)
    try:
        with output.muted():
            apply.execute([Action("server_setup", "")], run=Recorder(), resources=_res(tmp_path), root=tmp_path / "r")
    finally:
        output.configure(quiet=False)
    out = capsys.readouterr().out
    assert "==> First-time setup" in out and "Display name" in out and "==> Server certificate" not in out


def test_remote_route_and_off_write_kit_routes_atomically(tmp_path):
    from spoolwarden import remote
    ex = apply._Exec(Recorder(), _res(tmp_path), tmp_path)
    book = apply_systemd_units._under(ex.root, remote.KIT_ROUTES)
    apply_station_sync._remote_route(ex, "spoolwarden", 8710)
    assert book.read_text(encoding="utf-8") == "spoolwarden\n"
    assert not book.with_name(book.name + ".tmp").exists()
    apply_station_sync._remote_off(ex, "spoolwarden")
    assert book.read_text(encoding="utf-8") == ""
    assert not book.with_name(book.name + ".tmp").exists()


def test_http_probes_return_false_on_http_exception(monkeypatch):
    import http.client

    for exc in (http.client.BadStatusLine("bad"), http.client.IncompleteRead(b"part")):
        def _raise(*args, _exc=exc, **kwargs):
            raise _exc

        monkeypatch.setattr(apply_executor.urllib.request, "urlopen", _raise)
        assert apply_executor._http_ok("http://127.0.0.1:8710/api/health") is False
        assert apply_executor._https_local_ok("https://127.0.0.1:8710/api/health") is False
