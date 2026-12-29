"""Root in the demo does no more than an ordinary user: the commands that act on the machine once they have root
answer "Not in the demo." before they are started. Each line here is one entry of `cli/demo_gate.py`."""
from __future__ import annotations

import pytest

from spoolwarden import cli, config, demo, enterprise
from spoolwarden.cli import context, registry

REFUSED = (   # one command line for every command of the gate, and for every old spelling that leads to one
    "report", "logs", "uninstall", "backup create", "backup list", "backup keep 3", "backup password", "restore x.zip",
    "web passphrase", "config", "config set server_name x", "config theme dark",
    "features apply", "features setup server", "features on web", "features off web", "features menu",
    "modules enable web", "remote get-certificate", "certificate --renew", "cert --renew", "setup-code --new",
    "setup-code --revoke-trusted", "port 9000", "catalog token", "local-intake install", "local-intake update",
    "local-intake remove", "local-intake token", "local-intake share-corrections off", "tag-reader flash", "reader setup",
    "tag-reader revoke x", "weigh-station flash-display", "station flash-panel", "weigh-station panel-wifi",
    "station panel-wifi", "inventory api-clients add 192.168.1.40 --name x", "inventory api-clients remove 192.168.1.40",
    "inventory api-clients role 192.168.1.40 read-write", "inventory old-data remove",
    "enterprise create-admin x", "enterprise key-import x", "enterprise key-export --out k", "enterprise egress",
    "enterprise remove", "enterprise db status", "enterprise db start", "enterprise db upgrade", "enterprise db drill",
    "enterprise audit verify", "enterprise break-glass", "enterprise policy repair", "enterprise passkey list x",
)
KEPT = (      # these work on the demo's own data, or only show: root keeps them in the demo
    "setup-code", "port", "config show", "config theme", "certificate", "features", "features list", "catalog status",
    "local-intake status", "tag-reader list", "weigh-station pair", "inventory api-clients list", "inventory report",
    "enterprise status", "enterprise devices", "devices list", "printer list", "locations", "alerts list", "pair",
    "demo start", "status",
)


@pytest.fixture(autouse=True)
def demo_env(tmp_path, monkeypatch, mountable):
    for name in ("etc", "state", "opt", "backups"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    config.save(config.load())


@pytest.fixture
def started(monkeypatch) -> list[str]:
    """The commands that got as far as their handler (none is run)."""
    got: list[str] = []
    monkeypatch.setattr(registry, "dispatch_spec", lambda args, **_kw: got.append(args.cmd) or 0)
    monkeypatch.setattr(cli, "_dispatch_external", lambda args, **_kw: got.append(args.cmd) or 0)
    return got


def demo_on() -> None:
    demo.start(spoolman=type("E", (), {"get": lambda self, p: []})(), registry_load=lambda: {})


def as_user(monkeypatch, root: bool) -> None:
    monkeypatch.setattr(context, "_is_root", lambda: root)


@pytest.mark.parametrize("line", REFUSED)
def test_root_in_the_demo_is_refused_before_the_command_starts(monkeypatch, capsys, started, line):
    demo_on()
    as_user(monkeypatch, True)
    assert cli.main(line.split()) == 1
    assert demo.NOT_IN_DEMO in capsys.readouterr().err and started == []


@pytest.mark.parametrize("line", KEPT)
def test_root_in_the_demo_keeps_what_works_there(monkeypatch, started, line):
    demo_on()
    as_user(monkeypatch, True)
    assert cli.main(line.split()) == 0 and len(started) == 1


@pytest.mark.parametrize("root, in_demo", ((False, True), (True, False)))
def test_the_gate_is_silent_for_an_ordinary_user_and_outside_the_demo(monkeypatch, started, root, in_demo):
    if in_demo:
        demo_on()
    as_user(monkeypatch, root)
    for line in REFUSED:
        assert cli.main(line.split()) == 0, line
    assert len(started) == len(REFUSED)


def test_a_marker_on_an_enterprise_hub_does_not_stop_recovery(monkeypatch, started):
    demo_on()                                       # Enterprise refuses to start the demo: this marker is no real demo
    monkeypatch.setattr(enterprise, "is_enabled", lambda cfg=None: True)
    as_user(monkeypatch, True)
    assert cli.main(["enterprise", "emergency-unlock"]) == 0 and len(started) == 1
