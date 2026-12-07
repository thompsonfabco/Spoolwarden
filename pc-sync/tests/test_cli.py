import io
import json
import socket
import sys
import urllib.parse

import pytest

import orca_fixture
import studio_fixture
from fksync import statexml
from fksync import __main__ as cli
from fksync import client, store, studio
from tls_helper import TlsServer, make_cert

LINK_TOKEN = "LinkToken-Secret-0123456789abcdef"
CODE_TOKEN = "CodeToken-Secret-fedcba9876543210"


def _respond(m, p, b):
    if p == "/api/info":
        return 200, "application/json", {"name": "fk-server", "version": "0.2.0", "api": 1}
    if p == "/api/pair":
        if json.loads(b).get("code") == "123456":
            return 200, "application/json", {"token": CODE_TOKEN}
        return 401, "application/json", {"error": "unauthorized", "message": "invalid, expired or locked pairing code"}
    if p == "/api/sync/state":
        return 200, "application/json", {"owner": None, "you": "dev42", "user_id": None, "live_hash": None,
                                         "system_hash": None, "build": None, "last_attempt": None,
                                         "installed": None, "rebuild_requested": None}
    if p.startswith("/api/sync/live"):
        return 200, "application/json", {"live_hash": "x"}
    if p == "/api/sync/system":
        return 200, "application/json", {"system_hash": "y", "presets": 1}
    if p == "/api/sync/rebuild":
        return 202, "application/json", {"requested": True}
    return 404, "application/json", {"error": "not_found", "message": "no"}


@pytest.fixture(autouse=True)
def _studio_closed(monkeypatch):
    """The real tasklist would see this PC's own Bambu Studio; the CLI tests decide instead."""
    monkeypatch.setattr(studio, "running", lambda tasklist=None: False)
    monkeypatch.setattr(studio, "orca_running", lambda tasklist=None: False)
    monkeypatch.setattr(studio, "_registry_entries", lambda: [])


@pytest.fixture
def srv(tmp_path):
    cert, key, fp = make_cert(tmp_path / "cert")
    with TlsServer(cert, key, respond=_respond) as s:
        s.fp = fp
        yield s


@pytest.fixture
def paths(tmp_path):
    appdata, local = tmp_path / "appdata", tmp_path / "local"
    folders = studio_fixture.make(appdata, base={"Acme PLA": ({"name": "Acme PLA", "from": "User"},
                                                              {"setting_id": ""})})
    return appdata, local, folders


def _main(paths, *args, stdin=""):
    appdata, local, _ = paths
    old = sys.stdin
    sys.stdin = io.StringIO(stdin)
    try:
        return cli.main(["--appdata", str(appdata), "--localappdata", str(local), *args])
    finally:
        sys.stdin = old


def _dirs(paths):
    return store.AppDirs(paths[1] / "filament-kit-sync")


def _link(srv, scheme="fkit"):
    q = urllib.parse.urlencode({"h": "127.0.0.1", "p": srv.port, "t": LINK_TOKEN, "fp": srv.fp,
                                "ip": ["127.0.0.2"]}, doseq=True)
    return f"{scheme}://pair?{q}"


def test_pair_with_a_spoolwarden_link_pairs_like_the_old_one(srv, paths, capsys):
    assert _main(paths, "pair", stdin=_link(srv, "spoolwarden") + "\n") == 0
    dirs = _dirs(paths)
    assert store.load_token(dirs) == LINK_TOKEN
    cfg = store.load_config(dirs)
    assert cfg["host"] == "127.0.0.1" and cfg["port"] == srv.port and cfg["fp"] == srv.fp
    assert LINK_TOKEN not in capsys.readouterr().out


def test_pair_link_then_run_never_shows_token(srv, paths, capsys):
    assert _main(paths, "pair", stdin=_link(srv) + "\n") == 0
    dirs = _dirs(paths)
    assert store.load_token(dirs) == LINK_TOKEN
    cfg = store.load_config(dirs)
    assert cfg["host"] == "127.0.0.1" and cfg["port"] == srv.port and cfg["fp"] == srv.fp
    assert cfg["ips"] == ["127.0.0.2"] and cfg["device"] == "dev42"
    assert LINK_TOKEN not in json.dumps(cfg)
    assert _main(paths, "run") == 0
    out = capsys.readouterr()
    assert "Paste the pairing link, or type the Hub address:" in out.out
    assert "uploaded" in out.out
    log = dirs.log_file.read_text(encoding="utf-8")
    assert "uploaded" in log
    for text in (out.out, out.err, log):
        assert LINK_TOKEN not in text
    auths = {r["auth"] for r in srv.requests if r["path"].startswith("/api/sync")}
    assert auths == {f"Bearer {LINK_TOKEN}"}


def test_pair_address_confirms_fingerprint_then_code(srv, paths, capsys):
    stdin = f"127.0.0.1:{srv.port}\ny\n123456\n"
    assert _main(paths, "pair", stdin=stdin) == 0
    out = capsys.readouterr().out
    grouped = " ".join(srv.fp[i:i + 4] for i in range(0, 64, 4))
    assert grouped in out
    assert "Does this match the fingerprint shown by 'sudo spoolwarden pair'? [y/N]" in out
    assert "6-digit code:" in out
    dirs = _dirs(paths)
    assert store.load_token(dirs) == CODE_TOKEN
    assert store.load_config(dirs)["fp"] == srv.fp
    assert store.load_config(dirs)["ips"] == ["127.0.0.1"]
    assert _main(paths, "run", "--quiet") == 0
    out2 = capsys.readouterr()
    assert out2.out == ""
    log = dirs.log_file.read_text(encoding="utf-8")
    for text in (out, out2.out, out2.err, log):
        assert CODE_TOKEN not in text
    assert [r for r in srv.requests if r["path"] == "/api/pair"][0]["auth"] is None


def test_pair_address_declined_saves_nothing(srv, paths, capsys):
    assert _main(paths, "pair", stdin=f"127.0.0.1:{srv.port}\nn\n") == 1
    dirs = _dirs(paths)
    assert store.load_token(dirs) is None and store.load_config(dirs) == {}
    assert not [r for r in srv.requests if r["path"] == "/api/pair"]


def test_pair_wrong_code(srv, paths, capsys):
    assert _main(paths, "pair", stdin=f"127.0.0.1:{srv.port}\ny\n000000\n") == 1
    assert store.load_token(_dirs(paths)) is None
    assert "invalid" in capsys.readouterr().out


def test_pair_bad_code_format_not_sent(srv, paths):
    assert _main(paths, "pair", stdin=f"127.0.0.1:{srv.port}\ny\n12ab\n") == 1
    assert not [r for r in srv.requests if r["path"] == "/api/pair"]


def test_run_not_paired_exits_1_and_logs(paths, capsys):
    assert _main(paths, "run") == 1
    assert "pair" in _dirs(paths).log_file.read_text(encoding="utf-8")


def test_run_offline_exits_0_with_warning(srv, paths):
    assert _main(paths, "pair", stdin=_link(srv) + "\n") == 0
    dirs = _dirs(paths)
    cfg = store.load_config(dirs)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    cfg.update(host="127.0.0.1", ips=[], port=s.getsockname()[1])
    store.save_config(dirs, cfg)
    try:                                            # bound, never listening: refused, and no other worker can take the port
        assert _main(paths, "run", "--quiet") == 0      # offline is a warning, not a failure
    finally:
        s.close()
    log = dirs.log_file.read_text(encoding="utf-8")
    assert "warning" in log and "error" not in log and LINK_TOKEN not in log


def test_run_cert_changed_exits_1_sends_nothing(srv, paths):
    assert _main(paths, "pair", stdin=_link(srv) + "\n") == 0
    dirs = _dirs(paths)
    cfg = store.load_config(dirs)
    cfg["fp"] = "0" * 64
    store.save_config(dirs, cfg)
    n = len(srv.requests)
    assert _main(paths, "run", "--quiet") == 1
    log = dirs.log_file.read_text(encoding="utf-8")
    assert "error" in log and "certificate" in log
    assert len(srv.requests) == n


def test_pair_by_name_stores_connected_ip(srv, paths):
    assert _main(paths, "pair", stdin=f"localhost:{srv.port}\ny\n123456\n") == 0
    cfg = store.load_config(_dirs(paths))
    assert cfg["host"] == "localhost" and cfg["ips"] == ["127.0.0.1"]


def test_run_already_running_exits_0(srv, paths):
    assert _main(paths, "pair", stdin=_link(srv) + "\n") == 0
    dirs = _dirs(paths)
    with store.single_instance(dirs):
        assert _main(paths, "run", "--quiet") == 0


def test_status_and_unpair(srv, paths, capsys):
    appdata, local, folders = paths
    assert _main(paths, "pair", stdin=_link(srv) + "\n") == 0
    assert _main(paths, "run", "--quiet") == 0
    dirs = _dirs(paths)
    (dirs.installed).mkdir(parents=True)
    (dirs.installed / "BUILD.json").write_text(json.dumps({"stamp": "20261101-090000"}))
    st = statexml.read(dirs.state)
    st["stale"] = ["Old Preset A"]
    statexml.write(dirs.state, st)
    capsys.readouterr()
    assert _main(paths, "status") == 0
    out = capsys.readouterr().out
    assert f"127.0.0.1:{srv.port}" in out
    assert str(folders.user_filament) in out and "BambuStudioBeta" in out
    assert "uploaded" in out
    assert "20261101-090000" in out
    assert "Old Preset A" in out
    assert LINK_TOKEN not in out
    assert _main(paths, "unpair") == 0
    out = capsys.readouterr().out
    assert "dev42" in out
    assert store.load_token(dirs) is None and not dirs.config.exists()


def test_help_lists_commands_without_hidden_options(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = capsys.readouterr().out
    for word in ("pair", "run", "status", "unpair"):
        assert word in out
    assert "--appdata" not in out


def test_run_while_studio_open_exits_0(srv, paths, monkeypatch, capsys):
    assert _main(paths, "pair", stdin=_link(srv) + "\n") == 0
    monkeypatch.setattr(studio, "running", lambda tasklist=None: True)
    n = len(srv.requests)
    assert _main(paths, "run") == 0
    assert "studio_running" in capsys.readouterr().out
    assert [r["path"] for r in srv.requests[n:]] == ["/api/sync/heartbeat"]   # only the heartbeat


def test_run_with_orca_and_an_old_server_sends_nothing_for_orca(srv, paths, capsys):
    appdata = paths[0]
    orca_fixture.make(appdata, presets={"Acme PLA @SV08 MAX 0.4": ({"name": "Acme PLA @SV08 MAX 0.4"},
                                                                   {"setting_id": ""})})
    assert _main(paths, "pair", stdin=_link(srv) + "\n") == 0
    assert _main(paths, "run") == 0
    # this server's state has no orca_live_hash: it would store a target=orca zip as the Bambu live folder
    assert not [r for r in srv.requests if "target=orca" in r["path"]]
    assert any(r["path"].startswith("/api/sync/live") for r in srv.requests)
    capsys.readouterr()
    assert _main(paths, "status") == 0
    out = capsys.readouterr().out
    assert "Orca Slicer:     user " + orca_fixture.USER_ID in out
    assert "does not take Orca Slicer presets" in out
    assert "Orca install:    not found" in out


def test_status_without_orca(paths, capsys):
    assert _main(paths, "status") == 0
    assert "Orca Slicer:     not found on this PC" in capsys.readouterr().out


def test_stale_orca_pins_warn_and_fall_back(srv, paths, capsys):
    appdata, local, _ = paths
    orca_fixture.make(appdata)
    assert _main(paths, "pair", stdin=_link(srv) + chr(10)) == 0
    dirs = _dirs(paths)
    cfg = store.load_config(dirs)
    cfg.update(orca_install=str(local / "OrcaSlicer 2.4.0"), orca_user_id="gone-user")   # Orca moved on
    store.save_config(dirs, cfg)
    capsys.readouterr()
    assert _main(paths, "run") == 0
    out = capsys.readouterr().out
    assert "warning:" in out and "Ignoring the Orca Slicer pin" in out
    assert "error" not in out.lower()
    assert "Ignoring the Orca Slicer pin" in dirs.log_file.read_text(encoding="utf-8")
    assert _main(paths, "status") == 0
    out = capsys.readouterr().out
    assert "Ignoring the Orca Slicer pin" in out
    assert "Orca Slicer:     user " + orca_fixture.USER_ID in out and "(pinned in the config)" not in out


class _Tty(io.StringIO):
    def isatty(self):
        return True


def _tty_pair(paths, monkeypatch, hidden, typed="", env=None):
    """pair at a terminal: `hidden` is what getpass returns, `typed` the visible stdin; returns (code, prompts)."""
    appdata, local, _ = paths
    prompts = []

    def fake_getpass(prompt=""):
        prompts.append(prompt)
        return hidden
    monkeypatch.setattr("getpass.getpass", fake_getpass)
    monkeypatch.delenv("FKSYNC_SHOW_LINK", raising=False)
    monkeypatch.delenv("SPOOLWARDEN_SYNC_SHOW_LINK", raising=False)
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(sys, "stdin", _Tty(typed))
    rc = cli.main(["--appdata", str(appdata), "--localappdata", str(local), "pair"])
    return rc, prompts


def test_pair_link_is_read_without_echo_at_a_terminal(paths, srv, monkeypatch, capsys):  # FA-086
    rc, prompts = _tty_pair(paths, monkeypatch, _link(srv) + "\n")
    assert rc == 0
    assert len(prompts) == 1 and "not shown" in prompts[0]
    assert LINK_TOKEN not in capsys.readouterr().out


def test_pair_at_a_terminal_empty_link_asks_for_the_address_visibly(paths, srv, monkeypatch):
    rc, prompts = _tty_pair(paths, monkeypatch, "", typed=f"127.0.0.1:{srv.port}\ny\n123456\n")
    assert rc == 0
    assert len(prompts) == 1


@pytest.mark.parametrize("name", ["SPOOLWARDEN_SYNC_SHOW_LINK", "FKSYNC_SHOW_LINK"])
def test_pair_show_link_switch_keeps_the_visible_prompt(paths, srv, monkeypatch, name):
    rc, prompts = _tty_pair(paths, monkeypatch, "unused", typed=_link(srv) + "\n", env={name: "1"})
    assert rc == 0
    assert prompts == []


@pytest.mark.parametrize("value", ["0", "", "yes"])
def test_pair_show_link_switch_only_counts_when_it_is_1(paths, srv, monkeypatch, value):
    rc, prompts = _tty_pair(paths, monkeypatch, _link(srv) + "\n",
                            env={"SPOOLWARDEN_SYNC_SHOW_LINK": value, "FKSYNC_SHOW_LINK": value})
    assert rc == 0
    assert len(prompts) == 1 and "not shown" in prompts[0]


@pytest.mark.parametrize("scheme", ["fkit", "spoolwarden"])
def test_a_link_typed_at_the_visible_address_prompt_is_refused(paths, srv, monkeypatch, capsys, scheme):
    rc, prompts = _tty_pair(paths, monkeypatch, "", typed=_link(srv, scheme) + "\n")
    assert rc == 1
    out = capsys.readouterr().out
    assert "cannot be entered at the visible Server address prompt" in out
    assert LINK_TOKEN not in out


@pytest.mark.parametrize("mistyped", ["spoolwarden:/pair?h=127.0.0.1&t={t}", "spoolwarden:pair?t={t}"])
def test_a_mistyped_spoolwarden_link_is_refused_as_a_link_without_its_token(paths, capsys, mistyped):
    """A `spoolwarden:` link with a slash missing is still a link: refused as one, and its token is never printed."""
    assert _main(paths, "pair", stdin=mistyped.format(t=LINK_TOKEN) + "\n") == 1
    out = capsys.readouterr().out
    assert "That link does not work" in out and "port number" not in out
    assert LINK_TOKEN not in out


@pytest.mark.parametrize("mistyped", ["spoolwarden:/pair?h=127.0.0.1&t={t}", "spoolwarden:pair?t={t}"])
def test_a_mistyped_spoolwarden_link_at_the_visible_prompt_is_refused(paths, monkeypatch, capsys, mistyped):
    rc, prompts = _tty_pair(paths, monkeypatch, "", typed=mistyped.format(t=LINK_TOKEN) + "\n")
    assert rc == 1
    out = capsys.readouterr().out
    assert "cannot be entered at the visible Server address prompt" in out
    assert LINK_TOKEN not in out


def test_pair_with_a_bare_host_finds_the_hub_on_the_second_port(paths, srv, monkeypatch, capsys):
    """no port typed, so the Hub is looked for on 443, then 8710 (here: a closed port, then the Hub); the port found is saved."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    closed = s.getsockname()[1]
    s.close()
    monkeypatch.setattr(client, "HUB_PORTS", (closed, srv.port))
    rc, prompts = _tty_pair(paths, monkeypatch, "", typed="127.0.0.1\ny\n123456\n")
    assert rc == 0
    out = capsys.readouterr().out
    assert f"The Hub at 127.0.0.1:{srv.port} shows this certificate fingerprint" in out
    cfg = store.load_config(_dirs(paths))
    assert cfg["host"] == "127.0.0.1" and cfg["port"] == srv.port


def _paired_dirs(paths):
    dirs = _dirs(paths)
    dirs.ensure()
    store.save_config(dirs, {"host": "127.0.0.1", "port": 1, "fp": "ab", "device": "dev7"})
    return dirs


def test_status_and_unpair_read_the_config_under_the_lock(paths, monkeypatch, capsys):
    dirs = _paired_dirs(paths)
    real, held = store.load_config, []

    def spy(d):
        try:
            with store.single_instance(d):
                held.append(False)                  # the lock was free: nobody held it while the config was read
        except store.AlreadyRunning:
            held.append(True)
        return real(d)
    monkeypatch.setattr(store, "load_config", spy)
    assert _main(paths, "status") == 0
    assert held == [True]
    held.clear()
    assert _main(paths, "unpair") == 0
    assert held == [True] and not dirs.config.exists()
    assert "dev7" in capsys.readouterr().out


def test_unpair_waits_out_a_run_and_changes_nothing(paths, capsys):
    dirs = _paired_dirs(paths)
    with store.single_instance(dirs):               # a run holds the lock
        assert _main(paths, "unpair") == 1
    assert "in progress" in capsys.readouterr().out
    assert dirs.config.exists() and store.load_config(dirs)["device"] == "dev7"
    assert _main(paths, "unpair") == 0              # unlocked: as before
    assert not dirs.config.exists()


def test_status_while_a_run_holds_the_lock_still_answers(paths, capsys):
    dirs = _paired_dirs(paths)
    with store.single_instance(dirs):
        assert _main(paths, "status") == 0
    assert "127.0.0.1" in capsys.readouterr().out


@pytest.mark.parametrize("scheme", ["fkit", "spoolwarden"])
def test_the_settings_window_pairs_from_either_link_scheme(monkeypatch, scheme):
    """The Pair button in the settings window takes a spoolwarden:// link like an fkit: one."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from fksync import config_gui
    link = client.parse_link(f"{scheme}://pair?h=hub.local&p=8710&fp={'ab' * 32}&t={LINK_TOKEN}")
    finished = []
    monkeypatch.setattr(store, "single_instance", lambda dirs: nullcontext())
    monkeypatch.setattr(store, "recover_interrupted_pair", lambda dirs: None)
    monkeypatch.setattr(cli, "_finish_pair", lambda dirs, cfg, token, appdata, layout: finished.append((cfg, token)) or 0)
    done = []
    window = SimpleNamespace(
        controller=SimpleNamespace(dirs=SimpleNamespace(ensure=lambda: None), appdata=None, layout=None),
        root=SimpleNamespace(after=lambda delay, fn: fn()),
        _on_pair_done=lambda rc, err: done.append((rc, err)),
    )
    config_gui.ConfigWindow._pair_bg(window, f"{scheme}://pair?h=hub.local&p=8710&fp={'ab' * 32}&t={LINK_TOKEN}")
    assert done == [(0, "")]
    assert finished == [({"host": link.host, "port": link.port, "fp": link.fp, "ips": list(link.ips)}, LINK_TOKEN)]


def test_the_settings_window_refuses_an_address_as_a_link(monkeypatch):
    """A Hub called spoolwarden, given as spoolwarden:8710, is not a pairing link, so nothing is paired."""
    from types import SimpleNamespace

    from fksync import config_gui
    monkeypatch.setattr(cli, "_finish_pair", lambda *a: pytest.fail("must not pair"))
    done = []
    window = SimpleNamespace(controller=None, root=SimpleNamespace(after=lambda delay, fn: fn()),
                             _on_pair_done=lambda rc, err: done.append((rc, err)))
    config_gui.ConfigWindow._pair_bg(window, "spoolwarden:8710")
    assert done and done[0][0] == 1 and done[0][1]
