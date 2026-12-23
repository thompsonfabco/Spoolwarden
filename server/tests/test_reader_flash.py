"""`spoolwarden reader setup` over the server's USB (reader_flash.py): the kit's own image, then the settings over the
serial port, then the reader's report of its first start. A fake board speaks the firmware's line protocol
(reader/lib/reader_core/src/settings.h)."""
from __future__ import annotations

import argparse
import json
import subprocess

import pytest

from spoolwarden import cli, hostlayout, output, reader_flash as rf, reader_setup as rs, reader_tokens
from spoolwarden.cli import reader_usb
from step_lines import sentences

BASE = "https://kit.example.net/filament/reader"
BUILD = 1794000000


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Board:
    """What the firmware does: answers FK? (once it runs our build), takes FK-SET, restarts and reports its start."""

    def __init__(self, clock, build=None, wifi="ok", server="ok", refuse=None, line=None):
        self.clock, self.build, self.wifi, self.server, self.refuse = clock, build, wifi, server, refuse
        self.line = line                # what it answers FK? with once it has settings, whatever its state
        self.settings = None
        self.lines = []

    def port(self, name):
        board = self

        class Port:
            def __init__(self):
                self.out = []
                self.buf = b""

            def write(self, data):
                self.buf += data
                while b"\n" in self.buf:
                    one, self.buf = self.buf.split(b"\n", 1)
                    self._line(one + b"\n")

            def _line(self, data):
                board.lines.append(data.decode())
                cmd = data.decode().strip()
                if board.build is None:
                    return                      # a blank board, or another firmware: no answer
                if cmd == "FK?":
                    done = board.settings is not None
                    if done and board.line is not None:
                        self.out.append(board.line)
                        return
                    self.out.append(f"FK-READER {board.build} configured={int(done)} "
                                    f"wifi={board.wifi if done else '-'} server={board.server if done else '-'}\n")
                elif cmd.startswith("FK-SET "):
                    if board.refuse:
                        self.out.append(f"FK-ERR {board.refuse}\n")
                    else:
                        board.settings = json.loads(cmd[7:])
                        self.out.append("FK-OK\n")

            def readline(self):
                board.clock.t += 0.1
                return self.out.pop(0).encode() if self.out else b""

            def close(self):
                pass
        return Port()


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    image = tmp_path / "opt" / "resources" / "reader"
    image.mkdir(parents=True)
    (image / rf.IMAGE).write_bytes(b"\xe9fake image")
    (image / "VERSION").write_text(f"{BUILD}\n")
    return tmp_path


def _device(board, clock):
    return rf.Device("/dev/ttyACM0", opener=board.port, clock=clock, sleep=clock.sleep)


def _flasher(board, ok=True):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if ok:
            board.build = BUILD
        return subprocess.CompletedProcess(cmd, 0 if ok else 2, "", "")
    return run, calls


SETTINGS = {"ssid": "Home", "pass": "pw", "base": BASE, "token": "t" * 43, "buzzer_low": False}


def test_parse_hello():
    h = rf.parse_hello("FK-READER 1794000000 configured=1 wifi=ok server=unauth\r\n")
    assert (h.build, h.configured, h.wifi, h.server) == (BUILD, True, "ok", "unauth")
    assert rf.parse_hello("garbage") is None and rf.parse_hello("FK-READER x") is None


@pytest.mark.parametrize("line", [
    "FK-READER 1794000000 configured=1 wifi=ok server=-\n",     # joined the Wi-Fi; the Hub check has not ended: no report comes
    "FK-READER 1794000000 configured=1 wifi=ok server=o",       # cut short (the serial read timed out mid-line)
    "FK-READER 1794000000 configured=1 wifi=ok server=o\n",     # cut short, newline from a later write
    "FK-READER 1794000000 configured=1 wifi=f\n",
    "",
])
def test_a_late_or_cut_short_report_from_a_reader_that_joined_the_wifi_says_it_did_not_answer(env, line):
    """On 58731d34 a report cut after "server=o" read as "could not reach the kit". Never the Wi-Fi text, never the
    Hub text: the reader that joined the Wi-Fi and sent no whole report gets its own."""
    clock = Clock()
    board = Board(clock, build=BUILD, line=line)
    r = rf.setup("/dev/ttyACM0", dict(SETTINGS), device=_device(board, clock), run=_flasher(board)[0], say=lambda *a: None)
    assert not r.ok and r.message.startswith("The reader did not answer in time.")
    assert "join" not in r.message and "could not reach" not in r.message


def test_a_half_line_and_a_made_up_value_are_not_a_report():
    assert rf.parse_hello("FK-READER 1794000000 configured=1 wifi=ok server=o") is None
    assert rf.parse_hello("FK-READER 1794000000 configured=1 wifi=f server=-") is None
    assert rf.parse_hello("FK-READER 1794000000 configured=1 wifi=ok server=unauth").server == "unauth"


def test_the_bundled_image_is_found_installed(env):
    path, build = rf.bundled_image()
    assert path.name == rf.IMAGE and build == BUILD


def test_a_blank_board_is_flashed_then_set_up(env):
    clock = Clock()
    board = Board(clock)
    run, calls = _flasher(board)
    r = rf.setup("/dev/ttyACM0", dict(SETTINGS), device=_device(board, clock), run=run, say=lambda *a: None)
    assert r.ok and r.flashed and "joined 'Home'" in r.message
    assert calls and calls[0][-2:] == ["0x0", str(env / "opt" / "resources" / "reader" / rf.IMAGE)]
    assert "write-flash" in calls[0] and "esp32c3" in calls[0]
    assert board.settings == SETTINGS


def test_a_board_on_this_build_only_gets_its_settings(env):
    clock = Clock()
    board = Board(clock, build=BUILD)
    run, calls = _flasher(board)
    said = []
    r = rf.setup("/dev/ttyACM0", dict(SETTINGS), device=_device(board, clock), run=run, say=said.append)
    assert r.ok and not r.flashed and calls == [] and "settings only" in said[0]


def test_an_older_build_is_flashed(env):
    clock = Clock()
    board = Board(clock, build=BUILD - 1)
    run, calls = _flasher(board)
    assert rf.setup("/dev/ttyACM0", dict(SETTINGS), device=_device(board, clock), run=run, say=lambda *a: None).flashed


@pytest.mark.parametrize("wifi,server,words", [("fail", "-", "could not join the Wi-Fi network 'Home'"),
                                               ("ok", "unauth", "did not accept its token"),
                                               ("ok", "fail", "could not reach the Hub at")])
def test_a_failed_first_start_says_why_plainly(env, wifi, server, words):
    clock = Clock()
    board = Board(clock, build=BUILD, wifi=wifi, server=server)
    r = rf.setup("/dev/ttyACM0", dict(SETTINGS), device=_device(board, clock), run=_flasher(board)[0],
                 say=lambda *a: None)
    assert not r.ok and words in r.message


def test_a_hub_that_cannot_be_reached_is_named_by_its_home_address(env):
    clock = Clock()
    board = Board(clock, build=BUILD, wifi="ok", server="fail")
    home = dict(SETTINGS, base="https://fkhub.local:8443/reader", hub_ip="192.0.2.7")
    r = rf.setup("/dev/ttyACM0", home, device=_device(board, clock), run=_flasher(board)[0], say=lambda *a: None)
    assert not r.ok and "https://fkhub.local:8443/reader or at 192.0.2.7" in r.message
    assert "web.public_url" not in r.message


def test_refused_settings_and_a_failed_flash(env):
    clock = Clock()
    board = Board(clock, build=BUILD, refuse="ssid must be 1 to 32 bytes")
    r = rf.setup("/dev/ttyACM0", dict(SETTINGS), device=_device(board, clock), run=_flasher(board)[0],
                 say=lambda *a: None)
    assert not r.ok and "ssid must be 1 to 32 bytes" in r.message
    blank = Board(clock)
    r = rf.setup("/dev/ttyACM0", dict(SETTINGS), device=_device(blank, clock), run=_flasher(blank, ok=False)[0],
                 say=lambda *a: None)
    assert not r.ok and "esptool" in r.message and blank.settings is None


def test_no_bundled_image_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(rf, "bundled_image", lambda: None)
    clock = Clock()
    board = Board(clock)
    run, calls = _flasher(board)
    r = rf.setup("/dev/ttyACM0", dict(SETTINGS), device=_device(board, clock), run=run, say=lambda *a: None)
    assert not r.ok and calls == [] and "no Printer Station firmware" in r.message


# ---------------------------------------------------------------- the command
def _args(**kw):
    base = dict(name=None, ssid=None, source=None, port=None, out=None, ota_pubkey=None, token_file=None, base=BASE,
                secrets=None, buzzer=None, reflash=False, yes=True)       # --yes: the question before writing is tested apart
    base.update(kw)
    return argparse.Namespace(**base)


def _answers(*items):
    it = iter(items)
    return lambda prompt="": next(it)


@pytest.fixture
def usb(env, monkeypatch):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(rs, "find_readers", lambda: [rs.Reader("/dev/ttyACM0", None, "USB JTAG/serial debug unit")])
    monkeypatch.setattr(reader_usb, "_answers_as_panel", lambda port: False)    # no real board is asked
    got = {}

    def setup(port, settings, reflash=False, run=None, step=None):
        got.update(port=port, settings=settings, reflash=reflash)
        return got.get("result", rf.Result(True, "Done. The Printer Station joined 'Home' and reached the kit."))
    monkeypatch.setattr(rf, "setup", setup)
    return got


def _run():
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 3 if cmd[1] == "is-active" else 0, b"", b"")    # the station is not running
    return run, calls


def test_the_command_asks_three_things_and_prints_no_secret(usb, capsys):
    run, _ = _run()
    rc = reader_usb._reader_setup_usb(_args(), _answers("Home", "l"), _answers("wifi-pass", "wifi-pass"), run=run)
    assert rc == 0, capsys.readouterr().err
    s = usb["settings"]
    assert (s["ssid"], s["pass"], s["base"], s["buzzer_low"]) == ("Home", "wifi-pass", BASE, True)
    assert "ota_key" not in s and len(s["token"]) == 43 and usb["port"] == "/dev/ttyACM0"
    out = capsys.readouterr()
    assert "wifi-pass" not in out.out + out.err and s["token"] not in out.out + out.err
    assert "Done." in out.out and "Buzzer: low-triggered" in out.out
    assert [t["name"] for t in reader_tokens.TokenStore().list()] == ["printer-station"]


def test_an_empty_buzzer_answer_is_high_and_the_option_skips_the_question(usb):
    run, _ = _run()
    assert reader_usb._reader_setup_usb(_args(), _answers("Home", ""), _answers("password1", "password1"), run=run) == 0
    assert usb["settings"]["buzzer_low"] is False
    assert reader_usb._reader_setup_usb(_args(buzzer="low", ssid="Home"), _answers(), _answers("password1", "password1"), run=run) == 0
    assert usb["settings"]["buzzer_low"] is True


@pytest.mark.parametrize("answer, low", [("d", True), ("driver", True), ("l", True), ("b", False), ("bare", False)])
def test_the_buzzer_question_says_bare_buzzer_or_driver_board(usb, answer, low):
    prompts = []

    def ask(prompt=""):
        prompts.append(prompt)
        return "Home" if len(prompts) == 1 else answer
    assert reader_usb._reader_setup_usb(_args(), ask, _answers("password1", "password1"), run=_run()[0]) == 0
    assert "[b]are buzzer" in prompts[1] and "[d]river board" in prompts[1] and "3-pin" not in prompts[1]
    assert usb["settings"]["buzzer_low"] is low


def test_a_failed_setup_removes_the_new_token(usb, capsys):
    usb["result"] = rf.Result(False, "the reader could not join the Wi-Fi network 'Home'")
    run, _ = _run()
    assert reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high"), _answers(), _answers("password1", "password1"), run=run) == 1
    assert reader_tokens.TokenStore().list() == []
    assert "could not join" in capsys.readouterr().err


def test_a_board_that_answers_as_the_panel_is_never_written(usb, monkeypatch, capsys):
    """FA-040 for this path too: with the Printer Station unplugged, the station's button panel is the lone ESP32-C3."""
    asked = []
    monkeypatch.setattr(reader_usb, "_answers_as_panel", lambda port: asked.append(port) or True)
    run, _ = _run()
    assert reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high"), _answers(), _answers("password1", "password1"), run=run) == 1
    assert asked == ["/dev/ttyACM0"] and "settings" not in usb           # nothing flashed, no settings sent
    err = capsys.readouterr().err
    assert "answers as the intake station's button panel" in err and "nothing was written" in err
    assert reader_tokens.TokenStore().list() == []                       # the new token was removed


def test_two_boards_ask_which_and_none_says_plug_it_in(usb, monkeypatch, capsys):
    run, _ = _run()
    monkeypatch.setattr(rs, "find_readers", lambda: [rs.Reader("/dev/ttyACM0", None, "a"), rs.Reader("/dev/ttyACM1", None, "b")])
    monkeypatch.setattr(cli.output, "terminal", lambda: True)
    assert reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high", yes=False), _answers("2", "y"), _answers("password1", "password1"),
                                 run=run) == 0
    assert usb["port"] == "/dev/ttyACM1"
    monkeypatch.setattr(rs, "find_readers", lambda: [])
    assert reader_usb._reader_setup_usb(_args(), _answers(), _answers(), run=run) == 1
    assert "no ESP32 board" in capsys.readouterr().err


def test_the_station_service_is_stopped_and_started_again(usb):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")     # it runs
    assert reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high"), _answers(), _answers("password1", "password1"), run=run) == 0
    assert ["systemctl", "stop", "filament-kit-station.service"] in calls
    assert [c[1] for c in calls[-2:]] == ["start", "is-active"]     # started, then seen to run


def test_different_passwords_change_nothing(usb):
    run, _ = _run()
    assert reader_usb._reader_setup_usb(_args(ssid="Home"), _answers(), _answers("a", "b"), run=run) == 1
    assert "settings" not in usb and reader_tokens.TokenStore().list() == []


def test_not_root_without_a_token_file_changes_nothing(usb, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_is_root", lambda: False)
    assert reader_usb._reader_setup_usb(_args(), _answers(), _answers(), run=_run()[0]) == 3
    assert "administrator rights" in capsys.readouterr().err and "settings" not in usb


# ---------------------------------------------------------------- the port (review RK14)

def test_the_port_opens_with_dtr_and_rts_low(monkeypatch):
    """As station/panel.py opens the intake panel on the same boards: not held in reset or in its flash mode."""
    import sys
    import types
    seen = {}

    class Serial:
        def __init__(self):
            self.dtr = self.rts = True

        def open(self):
            seen.update(dtr=self.dtr, rts=self.rts, port=self.port, baud=self.baudrate)
    monkeypatch.setitem(sys.modules, "serial", types.SimpleNamespace(Serial=Serial))
    rf._open("/dev/ttyACM0")
    assert seen == {"dtr": False, "rts": False, "port": "/dev/ttyACM0", "baud": rf.BAUD}


def test_settings_go_after_an_answer_and_in_pieces(env):
    """FK? first in the same session, then FK-SET in CHUNK-sized writes that make one line."""
    clock = Clock()
    board = Board(clock, build=BUILD)
    writes = []
    real = board.port

    def port(name):
        p = real(name)
        w = p.write
        p.write = lambda data: writes.append(data) or w(data)
        return p
    dev = rf.Device("/dev/ttyACM0", opener=port, clock=clock, sleep=clock.sleep)
    big = dict(SETTINGS, root_ca="-----BEGIN CERTIFICATE-----\n" + "A" * 2000 + "\n-----END CERTIFICATE-----\n")
    dev.send_settings(big)
    assert writes[0] == b"FK?\n" and board.settings == big
    sets = [w for w in writes[1:] if w != b"FK?\n"]
    assert len(sets) > 1 and all(len(w) <= rf.CHUNK for w in sets)


def test_settings_are_not_sent_to_a_board_that_does_not_answer(env):
    clock = Clock()
    board = Board(clock)                      # blank: no answer to FK?
    dev = rf.Device("/dev/ttyACM0", opener=board.port, clock=clock, sleep=clock.sleep)
    with pytest.raises(rf.FlashError, match="did not answer before the settings"):
        dev.send_settings(dict(SETTINGS))
    assert not any(l.startswith("FK-SET") for l in board.lines)


# ---------------------------------------------------------------- the job's step lines (the design, components 8.4)

def test_a_blank_board_goes_through_the_five_steps(env):
    clock = Clock()
    board = Board(clock)
    told = []
    r = rf.setup("/dev/ttyACM0", dict(SETTINGS), device=_device(board, clock), run=_flasher(board)[0],
                 say=lambda *a: None, step=told.append)
    assert r.ok
    assert told == ["Writing the program", "Checking what was written", "Joining the Wi-Fi", "Reaching the Hub"]


def test_a_board_on_this_build_keeps_the_count_with_other_words(env):
    clock = Clock()
    board = Board(clock, build=BUILD)
    told = []
    r = rf.setup("/dev/ttyACM0", dict(SETTINGS), device=_device(board, clock), run=_flasher(board)[0],
                 say=lambda *a: None, step=told.append)
    assert r.ok and not r.flashed
    assert told == ["Keeping the program that is on the board", "Writing the settings", "Joining the Wi-Fi",
                    "Reaching the Hub"]


def test_a_reader_that_cannot_join_the_wifi_never_reaches_the_hub_step(env):
    clock = Clock()
    board = Board(clock, build=BUILD, wifi="fail")
    told = []
    r = rf.setup("/dev/ttyACM0", dict(SETTINGS), device=_device(board, clock), run=_flasher(board)[0],
                 say=lambda *a: None, step=told.append)
    assert not r.ok and told[-1] == "Joining the Wi-Fi" and "Reaching the Hub" not in told


def test_the_reader_command_writes_five_numbered_steps(env, monkeypatch, capsys):
    clock = Clock()
    board = Board(clock)
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(rs, "find_readers", lambda: [rs.Reader("/dev/ttyACM0", None, "USB JTAG/serial debug unit")])
    monkeypatch.setattr(reader_usb, "_answers_as_panel", lambda port: False)
    real, flasher = rf.setup, _flasher(board)[0]
    monkeypatch.setattr(rf, "setup", lambda port, settings, **kw: real(port, settings, device=_device(board, clock), **kw))

    def run(cmd, **kw):         # the station service is not running; esptool is the fake flasher
        if cmd[0] != "systemctl":
            return flasher(cmd, **kw)
        return subprocess.CompletedProcess(cmd, 3 if cmd[1] == "is-active" else 0, "", "")
    a = argparse.Namespace(source=None, out=None, secrets=None, pending=False, ssid="Home", port=None, buzzer="high",
                           name=None, base=BASE, ota_pubkey=None, token_file=None, reflash=False, yes=True)
    assert reader_usb._reader_setup_usb(a, lambda q: "", lambda q: "password1", run=run) == 0
    assert sentences(capsys.readouterr().out, 5) == [
        "Finding the board", "Writing the program", "Checking what was written", "Joining the Wi-Fi",
        "Reaching the Hub"]


# ---------------------------------------------------------------- the question before writing
def test_plain_setup_asks_before_it_overwrites_the_board(usb, monkeypatch, capsys):
    run, _ = _run()
    asked = []
    monkeypatch.setattr(cli.output, "terminal", lambda: True)
    for answer in ("n", ""):
        ask = _answers(answer)
        rc = reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high", yes=False), lambda p, a=ask: asked.append(p) or a(p),
                                   _answers("password1", "password1"), run=run)
        assert rc == 5 and "settings" not in usb and reader_tokens.TokenStore().list() == []
    assert len(asked) == 2 and all(" ".join(p.split()).endswith("replaced. [y/N]") for p in asked)
    said = " ".join(capsys.readouterr().out.split())
    assert said.count("Write the reader firmware to /dev/ttyACM0? What is on the board now is") == 2
    assert said.count("Nothing changed.") == 2
    assert reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high", yes=False), _answers("y"), _answers("password1", "password1"),
                                 run=run) == 0 and usb["port"] == "/dev/ttyACM0"


def test_plain_setup_piped_without_yes_writes_nothing_and_exits_2(usb, monkeypatch, capsys):
    run, _ = _run()
    monkeypatch.setattr(cli.output, "terminal", lambda: False)
    rc = reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high", yes=False), input, _answers("password1", "password1"), run=run)
    out, err = capsys.readouterr()
    assert rc == 2 and "settings" not in usb and out.count("[y/N]") == 0 and "--yes" in err


def test_the_setup_pages_job_is_not_asked(usb, monkeypatch):
    """`reader setup --pending` runs without a terminal: the page asked."""
    run, _ = _run()
    monkeypatch.setattr(cli.output, "terminal", lambda: False)
    monkeypatch.setattr(rf, "take_pending", lambda: {"ssid": "Home", "pass": "password1", "buzzer": "high"})
    assert reader_usb._reader_setup_usb(_args(pending=True, yes=False), input, None, run=run) == 0 and "settings" in usb


# ---------------------------------------------------------------- --port names a board the command would offer
def _two_boards(monkeypatch):
    monkeypatch.setattr(rs, "find_readers", lambda: [rs.Reader("/dev/ttyACM0", None, "a"), rs.Reader("/dev/ttyACM1", None, "b")])


@pytest.mark.parametrize("port", ["/dev/ttyUSB0", "/etc/passwd", "/dev/ttyACM7"])
def test_port_that_is_no_found_board_writes_nothing_and_exits_2(usb, port, capsys):
    run, _ = _run()
    rc = reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high", port=port), _answers(), _answers("password1", "password1"), run=run)
    out, err = capsys.readouterr()
    assert rc == 2 and "settings" not in usb and reader_tokens.TokenStore().list() == []
    assert err.startswith("Error: ") and port in err and "Fix: use one of: /dev/ttyACM0." in " ".join(err.split())


def test_port_with_no_board_found_says_none_were_found(usb, monkeypatch, capsys):
    monkeypatch.setattr(rs, "find_readers", lambda: [])
    run, _ = _run()
    assert reader_usb._reader_setup_usb(_args(port="/dev/ttyACM0"), _answers(), _answers(), run=run) == 2
    assert "no such board was found" in " ".join(capsys.readouterr().err.split()) and "settings" not in usb


def test_port_that_is_a_found_board_is_written(usb, monkeypatch):
    _two_boards(monkeypatch)
    run, _ = _run()
    assert reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high", port="/dev/ttyACM1"), _answers(), _answers("password1", "password1"),
                                 run=run) == 0 and usb["port"] == "/dev/ttyACM1"


@pytest.mark.parametrize("at_terminal", [False, True])
def test_yes_with_several_boards_stops_and_names_port(usb, monkeypatch, capsys, at_terminal):
    _two_boards(monkeypatch)
    monkeypatch.setattr(cli.output, "terminal", lambda: at_terminal)
    run, _ = _run()
    asked = []
    rc = reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high", yes=True), lambda p: asked.append(p) or "1",
                               _answers("password1", "password1"), run=run)
    out, err = capsys.readouterr()
    assert rc == 2 and asked == [] and "settings" not in usb and "[y/N]" not in out and "pick" not in out
    assert "Fix: name the reader's board with --port" in " ".join(err.split()) and "/dev/ttyACM1" in err


def test_a_port_that_answers_as_the_panel_is_refused_first_exit_2(usb, monkeypatch, capsys):
    """--port gets the scan's HELLO check too: before any question or token, and the Fix lists the other boards."""
    _two_boards(monkeypatch)
    monkeypatch.setattr(reader_usb, "_answers_as_panel", lambda port: port == "/dev/ttyACM0")
    run, _ = _run()
    rc = reader_usb._reader_setup_usb(_args(port="/dev/ttyACM0"), _answers(), _answers(), run=run)    # a question would raise
    err = " ".join(capsys.readouterr().err.split())
    assert rc == 2 and "settings" not in usb and reader_tokens.TokenStore().list() == []
    assert err.startswith("Error: /dev/ttyACM0 answers as the intake station's button panel") and "use one of: /dev/ttyACM1" in err


def test_an_empty_port_is_an_error_exit_2(usb, capsys):
    run, _ = _run()
    assert reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high", port=""), _answers(), _answers("password1", "password1"), run=run) == 2
    assert "settings" not in usb and "--port needs" in capsys.readouterr().err


def test_a_port_written_with_dots_is_the_board_found(usb, monkeypatch):
    _two_boards(monkeypatch)
    run, _ = _run()
    assert reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high", port="/dev/../dev/ttyACM1"), _answers(),
                                 _answers("password1", "password1"), run=run) == 0 and usb["port"] == "/dev/ttyACM1"


def test_an_explicit_port_still_asks_at_a_terminal(usb, monkeypatch):
    run, _ = _run()
    monkeypatch.setattr(cli.output, "terminal", lambda: True)
    asked = []
    rc = reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high", port="/dev/ttyACM0", yes=False),
                               lambda p: asked.append(p) or "n", _answers("password1", "password1"), run=run)
    assert rc == 5 and len(asked) == 1 and "settings" not in usb


def test_an_explicit_port_piped_without_yes_exits_2_with_yes_writes(usb, monkeypatch, capsys):
    run, _ = _run()
    monkeypatch.setattr(cli.output, "terminal", lambda: False)
    rc = reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high", port="/dev/ttyACM0", yes=False), input,
                               _answers("password1", "password1"), run=run)
    assert rc == 2 and "settings" not in usb and "--yes" in capsys.readouterr().err
    assert reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="high", port="/dev/ttyACM0", yes=True), input,
                                 _answers("password1", "password1"), run=run) == 0 and usb["port"] == "/dev/ttyACM0"


@pytest.mark.parametrize("start_rc,code", [(0, 0), (1, output.FAILED)])
def test_the_bundled_flash_starts_a_waiting_station_again(usb, monkeypatch, capsys, start_rc: int, code: int):
    monkeypatch.setattr(cli.context, "_no_systemd", lambda: False)
    log: list[str] = []                 # the systemctl verbs
    def run(cmd, **kw):
        log.append(cmd[1])
        if cmd[1] in ("start", "stop"):
            return subprocess.CompletedProcess(cmd, start_rc if cmd[1] == "start" else 0)
        if cmd[1] == "list-jobs":
            return subprocess.CompletedProcess(cmd, 0, f"12 {hostlayout.STATION_UNIT} start waiting\n")
        state = "active" if log[-2:-1] == ["start"] else "inactive"
        return subprocess.CompletedProcess(cmd, 0 if state == "active" else 3, state)
    rc = reader_usb._reader_setup_usb(_args(), _answers("Home", "l"), _answers("wifi-pass", "wifi-pass"), run=run)
    err = capsys.readouterr().err
    assert rc == code, err
    assert log.count("start") == 2 and (f"sudo systemctl start {hostlayout.STATION_UNIT}" in err) is bool(start_rc)


def test_the_bundled_flash_removes_the_new_token_when_the_station_will_not_stop_for_it(usb, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_no_systemd", lambda: False)
    stops: list[int] = []               # the second stop, the one before the write, fails
    def run(cmd, **kw):
        if cmd[1] == "stop":
            stops.append(1)
            return subprocess.CompletedProcess(cmd, int(len(stops) > 1))
        return subprocess.CompletedProcess(cmd, 3 if cmd[1] == "is-active" else 0, "")
    assert reader_usb._reader_setup_usb(_args(), _answers("Home", "l"), _answers("wifi-pass", "wifi-pass"), run=run) == 1
    assert len(stops) == 2 and "settings" not in usb and reader_tokens.TokenStore().list() == []
    assert "The new token was removed." in capsys.readouterr().err


@pytest.mark.parametrize("pending", [True, False])
def test_the_pages_job_marks_a_flash_whose_station_did_not_start(usb, monkeypatch, capsys, pending: bool):
    monkeypatch.setattr(cli.context, "_no_systemd", lambda: False)
    monkeypatch.setattr(rf, "take_pending", lambda: {"ssid": "Home", "pass": "password1", "buzzer": "high"})
    log: list[str] = []                 # the systemctl verbs; the unit is up until the last start, which fails
    def run(cmd, **kw):
        log.append(cmd[1])
        if cmd[1] == "is-active":
            up = "stop" not in log
            return subprocess.CompletedProcess(cmd, 0 if up else 3, "active" if up else "failed")
        return subprocess.CompletedProcess(cmd, 1 if cmd[1] == "start" else 0, "")
    args = _args(pending=True) if pending else _args(ssid="Home", buzzer="high")
    rc = reader_usb._reader_setup_usb(args, _answers("y"), _answers("password1", "password1"), run=run)
    out = capsys.readouterr().out
    assert rc == output.FAILED and "Reader token " in out and "tag-reader revoke " in out
    assert (f"==> station not started {hostlayout.STATION_UNIT}\n" in out) is pending


@pytest.mark.parametrize("board,flash,marker", [
    (0, 0, None), (1, 0, "==> reader flashed"),
    (0, 1, "==> station not started "), (1, 1, "==> station not started "),
])
def test_the_pages_marker_follows_what_runs_at_the_end(usb, monkeypatch, capsys, board: int, flash: int, marker):
    monkeypatch.setattr(cli.context, "_no_systemd", lambda: False)
    monkeypatch.setattr(rf, "take_pending", lambda: {"ssid": "Home", "pass": "password1", "buzzer": "high"})
    codes = [board, flash]              # the exit codes of the start after the board question and after the flash
    states = ["active"]
    def run(cmd, **kw):
        if cmd[1] == "start":
            code = codes.pop(0)
            states.append("active" if code == 0 else "failed")
            return subprocess.CompletedProcess(cmd, code)
        up = states[-1] == "active"
        return subprocess.CompletedProcess(cmd, 0 if cmd[1] != "is-active" or up else 3, states[-1] if cmd[1] == "is-active" else "")
    rc = reader_usb._reader_setup_usb(_args(pending=True), _answers("y"), _answers("password1", "password1"), run=run)
    marked = [line for line in capsys.readouterr().out.splitlines() if line.startswith("==> reader") or line.startswith("==> station")]
    assert not codes and rc == (output.FAILED if board or flash else 0)
    want = [] if marker is None else [marker if marker.endswith("flashed") else marker + hostlayout.STATION_UNIT]
    assert marked == want
