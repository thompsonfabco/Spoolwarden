"""`spoolwarden reader setup` (reader_setup.py): a Printer Station set up with today's firmware, whose settings are
compiled in from secrets.h. Nothing secret is printed; a token nobody holds is removed."""
from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest

from spoolwarden.cli import cmd_reader, reader_usb
from spoolwarden import cli, config, hostlayout, output, pairing, reader_setup as rs, reader_tokens

TOKEN = "A" * 20 + "b-c_d" + "9" * 18                          # the shape token_urlsafe(32) makes: 43 characters
KEY = "-----BEGIN PUBLIC KEY-----\nMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEabc+/=\nxyz=\n-----END PUBLIC KEY-----\n"
BASE = "https://kit.example.net/filament/reader"


@pytest.fixture(autouse=True)
def _no_station_owed(monkeypatch):
    monkeypatch.setattr(reader_usb, "_owed", [])
    monkeypatch.setattr(reader_usb, "_failed", [])


def test_c_strings_escape_everything_that_could_end_or_bend_the_literal():
    assert rs.c_string('a"b\\c?d') == '"a\\042b\\134c\\077d"'
    assert rs.c_string("é\n") == '"\\303\\251\\012"'
    assert rs.c_string("\x01" + "7") == '"\\0017"'                # three octal digits: the 7 stays a character


@pytest.mark.skipif(shutil.which("cc") is None, reason="needs a C compiler")
def test_the_written_strings_compile_back_to_the_same_bytes(tmp_path):
    text = 'na"me\\ ?? é\t\x01' + "7" + "ü" * 3
    src = tmp_path / "t.c"
    src.write_text('#include <stdio.h>\nint main(void){fputs(' + rs.c_string(text) + ', stdout);return 0;}\n')
    subprocess.run(["cc", "-trigraphs", "-o", str(tmp_path / "t"), str(src)], check=True)
    assert subprocess.run([str(tmp_path / "t")], capture_output=True).stdout == text.encode()


def test_secrets_h_has_every_setting_and_checks_them():
    text = rs.secrets_h("Home", "pa\"ssword", BASE, TOKEN, KEY)
    assert 'WIFI_SSID = "Home";' in text and 'WIFI_PASS = "pa\\042ssword";' in text
    assert f'READER_BASE = "{BASE}";' in text and f'READER_TOKEN = "{TOKEN}";' in text
    assert f'OTA_PUBKEY = R"KEY({KEY})KEY";' in text
    assert 'WIFI_PASS = "";' in rs.secrets_h("Home", "", BASE, TOKEN, KEY)
    assert f'WIFI_PASS = "{"p" * 63}";' in rs.secrets_h("Home", "p" * 63, BASE, TOKEN, KEY)
    for args, msg in [(("", "password", BASE, TOKEN, KEY), "Wi-Fi name"),
                      (("x" * 33, "password", BASE, TOKEN, KEY), "Wi-Fi name"),
                      (("H", "p", BASE, TOKEN, KEY), "8 to 63 characters, or empty"),
                      (("H", "1234567", BASE, TOKEN, KEY), "8 to 63 characters, or empty"),
                      (("H", "p" * 64, BASE, TOKEN, KEY), "8 to 63 characters, or empty"),
                      (("H", "password", BASE, "short", KEY), "token")]:
        with pytest.raises(rs.SetupError, match=msg):
            rs.secrets_h(*args)


def test_the_update_key_must_be_a_pem_public_key():
    assert rs.pubkey(None) == (rs.PLACEHOLDER_KEY, False)
    assert rs.pubkey(KEY.replace("\n", "\r\n")) == (KEY, True)
    for bad in ("hello", KEY + ")KEY\";", "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"):
        with pytest.raises(rs.SetupError):
            rs.pubkey(bad)


@pytest.fixture
def hub(monkeypatch):
    """The Hub's certificate in the etc folder, its home name and its addresses."""
    etc = config.paths().etc
    etc.mkdir(parents=True, exist_ok=True)
    pairing.make_cert("fkhub", ["192.0.2.7"], etc)
    monkeypatch.setattr(pairing, "short_hostname", lambda: "fkhub")
    monkeypatch.setattr(pairing, "local_ips", lambda: ["192.0.2.7", "192.0.2.8"])
    return (etc / "cert.pem").read_text(encoding="ascii")


def test_reader_base_is_the_hubs_home_address_whatever_the_public_one(hub):
    home = "https://fkhub.local:8443/reader"
    assert rs.reader_base({"port": 8443}) == home
    assert rs.reader_base({"port": 8443, "web": {"public_url": "https://kit.example.net/filament/"}}) == home
    assert rs.reader_base({"port": 8443, "web": {"public_url": "http://kit.local/filament"}}) == home


def test_reader_base_takes_its_name_from_the_certificate_not_the_hostname_now(hub, monkeypatch):
    """The certificate is made once, at install. A host renamed since (or a backup restored on another host) must not
    give readers a name the certificate lacks: on 58731d34 this said https://newname.local."""
    monkeypatch.setattr(pairing, "short_hostname", lambda: "newname")
    assert rs.cert_local_name() == "fkhub.local"
    assert rs.reader_base({"port": 8443}) == "https://fkhub.local:8443/reader"


def test_reader_base_takes_the_current_name_when_the_certificate_has_it_too(tmp_path, monkeypatch):
    etc = config.paths().etc
    pairing.make_cert("one", ["192.0.2.7"], etc, extra_dns=["two.local", "Three.local", "plain.example.net"])
    monkeypatch.setattr(pairing, "short_hostname", lambda: "Three")
    assert rs.cert_local_name() == "three.local"
    monkeypatch.setattr(pairing, "short_hostname", lambda: "other")
    assert rs.cert_local_name() == "one.local"          # else the first of its .local names, sorted


def test_a_certificate_without_a_local_name_or_none_refuses_with_a_text_that_says_so(tmp_path, monkeypatch):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    import datetime as dt
    etc = config.paths().etc
    etc.mkdir(parents=True, exist_ok=True)
    with pytest.raises(rs.SetupError, match="no .local name"):         # no certificate at all
        rs.reader_base({"port": 8443})
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "hub.example.net")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now + dt.timedelta(days=9))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("hub.example.net")]), critical=False)
            .sign(key, hashes.SHA256()))
    (etc / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    with pytest.raises(rs.SetupError) as e:
        rs.reader_base({"port": 8443})
    assert "sudo spoolwarden certificate --renew" in str(e.value) and "no .local name" in str(e.value)


def test_home_settings_are_the_certificate_the_first_address_and_the_printer(hub, monkeypatch):
    from spoolwarden.bridge import registry
    serial = registry.add_bambu("01P00A000000001", "Garage", "X1C", "192.0.2.50", "12345678").serial
    assert rs.home_settings(serial) == {"root_ca": hub, "hub_ip": "192.0.2.7", "printer": serial}
    assert rs.home_settings()["printer"] == ""
    monkeypatch.setattr(pairing, "local_ips", lambda: [])
    assert rs.home_settings()["hub_ip"] == ""


def test_home_settings_without_the_certificate_say_so(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "paths", lambda: type("P", (), {"etc": tmp_path})())
    with pytest.raises(rs.SetupError, match="certificate"):
        rs.home_settings()
    (tmp_path / "cert.pem").write_text("hello")
    with pytest.raises(rs.SetupError, match="not a certificate"):
        rs.home_settings()


def test_secrets_h_carries_the_hubs_certificate_and_address_only_when_given(hub):
    text = rs.secrets_h("Home", "password1", BASE, TOKEN, KEY, home=rs.home_settings())
    assert f'READER_ROOT_CA R"CERT({hub})CERT"' in text
    assert '#define READER_HUB_IP "192.0.2.7"\n' in text
    assert "READER_PRINTER" not in text
    plain = rs.secrets_h("Home", "password1", BASE, TOKEN, KEY)
    assert "READER_ROOT_CA" not in plain
    assert "READER_HUB_IP" not in plain


def _usb(sysfs, name, vid, tty, product="USB JTAG/serial debug unit"):
    d = sysfs / name
    (d / f"{name}:1.0" / "tty" / tty).mkdir(parents=True)
    (d / "idVendor").write_text(vid + "\n")
    (d / "product").write_text(product + "\n")


@pytest.mark.skipif(sys.platform == "win32", reason="sysfs names like 1-1:1.0 are not Windows folder names")
def test_only_espressif_boards_with_a_tty_are_found(tmp_path):
    sysfs = tmp_path / "sys"
    _usb(sysfs, "1-1", "303a", "ttyACM0")
    _usb(sysfs, "1-2", "10c4", "ttyUSB0", "CP2102")              # someone else's serial adapter
    (sysfs / "1-3").mkdir()                                      # a hub without idVendor read
    found = rs.find_readers(sysfs, tmp_path / "no-by-id")
    assert [(r.port, r.product) for r in found] == [("/dev/ttyACM0", "USB JTAG/serial debug unit")]
    assert rs.find_readers(tmp_path / "nothing", tmp_path / "no-by-id") == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and links")
def test_secrets_are_written_0600_and_never_through_a_link(tmp_path):
    p = tmp_path / "secrets.h"
    rs.write_private(p, "x")
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and p.read_text() == "x"
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    (tmp_path / "secrets.h.tmp").symlink_to(target)               # a planted temporary name is replaced, not followed
    rs.write_private(p, "y")
    assert target.read_text() == "keep" and p.read_text() == "y"


def _source(tmp_path) -> Path:
    src = tmp_path / "checkout" / "reader"
    (src / "src").mkdir(parents=True, exist_ok=True)
    (src / "platformio.ini").write_text("[env:esp32-c3-supermini]\n")
    (src / "src" / "main.cpp").write_text("int main(){}\n")
    (src / ".pio").mkdir(exist_ok=True)                                        # an old build is not copied
    return src


def test_flash_builds_a_private_copy_and_deletes_it(tmp_path):
    src = _source(tmp_path)
    seen = {}

    def run(cmd):
        tree = Path(cmd[cmd.index("-d") + 1])
        seen.update(cmd=cmd, secrets=(tree / "src" / "secrets.h").read_text(), tree=tree,
                    pio_copied=(tree / ".pio").exists(),
                    mode=stat.S_IMODE((tree / "src" / "secrets.h").stat().st_mode))
        return subprocess.CompletedProcess(cmd, 0)

    assert rs.flash(src, "SECRET", "/dev/ttyACM0", "/usr/bin/pio", run=run) == 0
    assert seen["cmd"][-6:] == ["-e", "esp32-c3-supermini", "-t", "upload", "--upload-port", "/dev/ttyACM0"]
    assert seen["secrets"] == "SECRET" and not seen["pio_copied"]
    if sys.platform != "win32":
        assert seen["mode"] == 0o600
    assert not seen["tree"].exists() and not (src / "src" / "secrets.h").exists()
    with pytest.raises(rs.SetupError, match="source folder"):
        rs.flash(tmp_path, "S", "/dev/ttyACM0", "/usr/bin/pio", run=run)


# ---------- the command ----------

def _args(**kw) -> argparse.Namespace:
    base = dict(name="bench", ssid="Home", source=None, port=None, out=None, ota_pubkey=None, token_file=None,
                base=BASE, secrets=None, buzzer="high")
    base.update(kw)
    return argparse.Namespace(**base)


def _secret(*answers):
    it = iter(answers)
    return lambda prompt: next(it)


def test_setup_writes_the_file_with_a_new_token_and_prints_no_secret(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.delenv("SUDO_UID", raising=False)
    out = tmp_path / "secrets.h"
    assert cmd_reader.cmd_reader_setup(_args(out=str(out)), ask_secret=_secret("wifi-pass", "wifi-pass")) == 0
    text = out.read_text()
    tid, = [t["id"] for t in reader_tokens.TokenStore().list()]
    tok = text.split('READER_TOKEN = "')[1].split('"')[0]
    assert len(tok) == 43 and 'WIFI_PASS = "wifi-pass"' in text and f'READER_BASE = "{BASE}"' in text
    printed = capsys.readouterr()
    assert tok not in printed.out + printed.err and "wifi-pass" not in printed.out + printed.err
    assert f"reader revoke {tid}" in printed.out and "refuses every update" in printed.out


def test_a_token_file_needs_no_root_and_makes_no_token(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.context, "_is_root", lambda: False)
    (tmp_path / "tok").write_text(TOKEN + "\n")
    (tmp_path / "key.pem").write_text(KEY)
    out = tmp_path / "secrets.h"
    assert cmd_reader.cmd_reader_setup(_args(out=str(out), token_file=str(tmp_path / "tok"), ota_pubkey=str(tmp_path / "key.pem")),
                                ask_secret=_secret("password1", "password1")) == 0
    assert TOKEN in out.read_text() and KEY in out.read_text() and reader_tokens.TokenStore().list() == []


def test_without_root_or_a_token_file_nothing_happens(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_is_root", lambda: False)
    assert cmd_reader.cmd_reader_setup(_args(out=str(tmp_path / "s.h")), ask_secret=_secret("password1", "password1")) == 3
    assert "administrator rights" in capsys.readouterr().err and not (tmp_path / "s.h").exists()


def test_two_different_passwords_change_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    assert cmd_reader.cmd_reader_setup(_args(out=str(tmp_path / "s.h")), ask_secret=_secret("one", "two")) == 1
    assert not (tmp_path / "s.h").exists() and reader_tokens.TokenStore().list() == []


def test_a_bad_wifi_name_is_refused_before_a_token_is_made(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    assert cmd_reader.cmd_reader_setup(_args(out=str(tmp_path / "s.h"), ssid="x" * 40), ask_secret=_secret("password1", "password1")) == 1
    assert reader_tokens.TokenStore().list() == []


def test_an_unknown_printer_is_exit_2_with_the_text_and_nothing_is_made(hub, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(rs, "reader_base", lambda cfg: BASE)
    out = tmp_path / "secrets.h"
    assert cmd_reader.cmd_reader_setup(_args(out=str(out), base=None, printer="nope"), ask_secret=_secret("password1", "password1")) == 2
    assert rs.UNKNOWN_PRINTER in capsys.readouterr().err
    assert not out.exists() and reader_tokens.TokenStore().list() == []


def test_nothing_else_said_is_the_usb_setup(monkeypatch):
    """No --source, --out or --secrets: the Printer Station on this server's USB (test_reader_flash.py)."""
    got = []
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(cmd_reader, "_reader_setup_usb", lambda a, ask, ask_secret: got.append(a) or 0)
    assert cmd_reader.cmd_reader_setup(_args()) == 0 and len(got) == 1


def _flash_env(monkeypatch, tmp_path, rc, readers=1):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(rs, "find_pio", lambda who=None: "/usr/bin/pio")
    monkeypatch.setattr(rs, "owner", lambda: None)
    monkeypatch.setattr(reader_usb, "_answers_as_panel", lambda port: False)
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")                 # no systemctl here; the stop/start has its own test
    monkeypatch.setattr(rs, "find_readers", lambda: [rs.Reader(f"/dev/ttyACM{i}", None, "JTAG") for i in range(readers)])
    calls = []

    def flash(source, text, port, pio, who=None):
        calls.append((port, text))
        return rc
    monkeypatch.setattr(rs, "flash", flash)
    return calls


def test_a_failed_flash_removes_the_token_nobody_holds(tmp_path, monkeypatch, capsys):
    calls = _flash_env(monkeypatch, tmp_path, rc=1)
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path))), ask=lambda p: "y",
                                ask_secret=_secret("password1", "password1")) == 1
    assert calls and calls[0][0] == "/dev/ttyACM0"
    assert reader_tokens.TokenStore().list() == [] and "token was removed" in " ".join(capsys.readouterr().err.split())


def test_a_good_flash_keeps_the_token(tmp_path, monkeypatch, capsys):
    _flash_env(monkeypatch, tmp_path, rc=0)
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path))), ask=lambda p: "y",
                                ask_secret=_secret("password1", "password1")) == 0
    assert len(reader_tokens.TokenStore().list()) == 1 and "Flashed. The reader joins Home" in capsys.readouterr().out


def test_two_boards_need_a_port_and_none_says_check_the_cable(tmp_path, monkeypatch, capsys):
    _flash_env(monkeypatch, tmp_path, rc=0, readers=2)
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path))), ask_secret=_secret("password1", "password1")) == 2
    assert "Fix: name the reader's board with --port" in " ".join(capsys.readouterr().err.split())
    _flash_env(monkeypatch, tmp_path, rc=0, readers=0)
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path))), ask_secret=_secret("password1", "password1")) == 1
    assert "data cable" in capsys.readouterr().err and reader_tokens.TokenStore().list() == []


def test_without_platformio_it_says_how_to_add_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(rs, "find_pio", lambda who=None: None)
    monkeypatch.setattr(rs, "owner", lambda: rs.Owner("someone", 1000, 1000, Path("/home/someone")))
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path)))) == 1
    err = capsys.readouterr().err
    joined = " ".join(err.split())
    assert "someone's account" in joined and "not with sudo" in joined
    assert any("python3 -m pip install --user platformio" in x.strip() for x in err.splitlines()), err   # the command: one line


def test_main_routes_reader_setup(monkeypatch):
    got = {}
    monkeypatch.setattr(cli.cmd_reader, "cmd_reader_setup", lambda a: got.update(vars(a)) or 0)
    assert cli.main(["reader", "setup", "--out", "s.h", "--ssid", "Home", "--ota-pubkey", "k.pem"]) == 0
    assert got["out"] == "s.h" and got["ssid"] == "Home" and got["ota_pubkey"] == "k.pem" and got["source"] is None


# ---------- under sudo: the owner's PlatformIO, run as the owner ----------

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX users")


def _me(home):
    import pwd
    pw = pwd.getpwuid(os.getuid())
    return pw.pw_name, rs.Owner(pw.pw_name, pw.pw_uid, pw.pw_gid, home)


@posix
def test_the_owner_is_the_user_behind_sudo(tmp_path):
    name, me = _me(tmp_path)
    got = rs.owner({"SUDO_USER": name, "SUDO_UID": str(me.uid)})
    assert got is not None and (got.name, got.uid, got.gid) == (me.name, me.uid, me.gid)
    assert rs.owner({}) is None and rs.owner({"SUDO_USER": "root", "SUDO_UID": "0"}) is None
    assert rs.owner({"SUDO_USER": name, "SUDO_UID": str(me.uid + 1)}) is None           # a name and uid that disagree
    assert rs.owner({"SUDO_USER": "no-such-user-fk", "SUDO_UID": "4242"}) is None


@posix
@pytest.mark.parametrize("where", [".local/bin", ".platformio/penv/bin"])
def test_pio_is_found_in_the_owners_home_not_roots(tmp_path, where, monkeypatch):
    _, me = _me(tmp_path / "home")
    f = me.home / where / "pio"
    f.parent.mkdir(parents=True)
    f.write_text("#!/bin/sh\n")
    f.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))          # sudo's PATH has neither folder
    assert rs.find_pio(me) == str(f)
    f.chmod(0o644)                                                # not executable: not taken
    assert rs.find_pio(rs.Owner(me.name, me.uid, me.gid, tmp_path / "nobody")) in (None, "/usr/local/bin/pio",
                                                                                     "/usr/bin/pio", "/usr/local/bin/platformio", "/usr/bin/platformio")


@posix
def test_flash_as_the_owner_runs_pio_as_them_with_their_home_and_groups(tmp_path):
    src = _source(tmp_path)
    _, me = _me(tmp_path / "home")
    seen = {}

    def run(cmd, **kw):
        tree = Path(cmd[cmd.index("-d") + 1])
        st = (tree / "src" / "secrets.h").stat()
        seen.update(kw=kw, owner=(st.st_uid, st.st_gid), mode=stat.S_IMODE(st.st_mode),
                    work_mode=stat.S_IMODE(tree.parent.stat().st_mode), tree=tree)
        return subprocess.CompletedProcess(cmd, 0)

    assert rs.flash(src, "SECRET", "/dev/ttyACM0", "/home/x/.local/bin/pio", run=run, who=me) == 0
    kw = seen["kw"]
    assert (kw["user"], kw["group"]) == (me.uid, me.gid) and me.gid in kw["extra_groups"]
    assert kw["env"]["HOME"] == str(me.home) and kw["env"]["USER"] == me.name
    assert kw["env"]["PATH"].split(os.pathsep)[:2] == [str(me.home / ".platformio/penv/bin"), str(me.home / ".local/bin")]
    assert "SECRET" not in repr(kw["env"])
    assert seen["owner"] == (me.uid, me.gid) and seen["mode"] == 0o600 and seen["work_mode"] == 0o700
    assert not seen["tree"].exists()


@posix
def test_out_never_replaces_a_path_that_is_not_the_callers_file(tmp_path):
    mine = tmp_path / "mine.h"
    mine.write_text("old")
    assert rs.out_ok(tmp_path / "new.h", os.getuid()) and rs.out_ok(mine, os.getuid())
    assert not rs.out_ok(mine, os.getuid() + 1)                   # someone else's file (as root: /etc/hosts)
    assert not rs.out_ok(tmp_path, os.getuid())                   # a folder
    (tmp_path / "link.h").symlink_to(mine)
    assert not rs.out_ok(tmp_path / "link.h", os.getuid())        # a link, even to a file of mine


@posix
def test_setup_refuses_an_out_path_it_must_not_replace(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(rs, "owner", lambda: rs.Owner("someone", os.getuid() + 1, os.getgid(), tmp_path))
    for pad in range(40):       # the error is wrapped at 80 columns: a path of any length may split the words, so the folder's name grows
        victim = tmp_path / ("d" * pad) / "hosts"
        victim.parent.mkdir(exist_ok=True)
        victim.write_text("127.0.0.1 localhost\n")
        assert cmd_reader.cmd_reader_setup(_args(out=str(victim)), ask_secret=_secret("password1", "password1")) == 1
        assert victim.read_text() == "127.0.0.1 localhost\n" and reader_tokens.TokenStore().list() == []
        err = capsys.readouterr().err
        assert "not a file of yours" in " ".join(err.split())      # on one line or two
        assert str(victim) in err                                  # the path is never cut by the wrapping (the design, command line: breaks only at spaces)


# ---------- the buzzer's trigger (reader/src/main.cpp: no line in secrets.h = the older low-triggered module) ----------

def test_secrets_h_says_the_buzzer_trigger():
    assert "#define READER_BUZZER_ACTIVE_LOW 0\n" in rs.secrets_h("Home", "password1", BASE, TOKEN, KEY)
    assert "#define READER_BUZZER_ACTIVE_LOW 1\n" in rs.secrets_h("Home", "password1", BASE, TOKEN, KEY, buzzer_active_low=True)


@pytest.mark.parametrize("buzzer,line,said", [("high", "0", "high-triggered"), ("low", "1", "low-triggered")])
def test_setup_writes_the_buzzer_choice_and_says_it(tmp_path, monkeypatch, capsys, buzzer, line, said):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.delenv("SUDO_UID", raising=False)
    out = tmp_path / "secrets.h"
    assert cmd_reader.cmd_reader_setup(_args(out=str(out), buzzer=buzzer), ask_secret=_secret("password1", "password1")) == 0
    assert f"#define READER_BUZZER_ACTIVE_LOW {line}\n" in out.read_text()
    assert f"Buzzer: {said}" in capsys.readouterr().out


def test_the_buzzer_option_defaults_to_high(monkeypatch):
    got = {}
    monkeypatch.setattr(cli.cmd_reader, "cmd_reader_setup", lambda a: got.update(vars(a)) or 0)
    assert cli.main(["reader", "setup", "--out", "s.h"]) == 0 and got["buzzer"] is None     # high in a build; asked over USB
    assert cli.main(["reader", "setup", "--out", "s.h", "--buzzer", "low"]) == 0 and got["buzzer"] == "low"


def _refused(monkeypatch, tmp_path, capsys, rc=1, **kw):
    calls = _flash_env(monkeypatch, tmp_path, rc=0)
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path))), ask_secret=_secret("password1", "password1"), **kw) == rc
    assert calls == [] and reader_tokens.TokenStore().list() == []
    return capsys.readouterr()


def test_a_lone_board_is_not_flashed_unless_the_owner_says_yes(tmp_path, monkeypatch, capsys):
    for answer in ("", "n", "no"):
        out = _refused(monkeypatch, tmp_path, capsys, rc=5, ask=lambda p, a=answer: a)
        assert "Nothing changed." in out.out


def test_the_end_of_input_at_the_question_is_a_no(tmp_path, monkeypatch, capsys):
    def no_answer(prompt):
        raise EOFError
    assert "Nothing changed." in _refused(monkeypatch, tmp_path, capsys, rc=5, ask=no_answer).out


def test_a_lone_board_with_no_terminal_and_no_yes_is_not_flashed_exit_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.output, "terminal", lambda: False)
    out = _refused(monkeypatch, tmp_path, capsys, rc=2)
    assert out.out == "" and out.err.startswith("Error: ") and "--yes" in out.err


def test_yes_writes_a_lone_board_without_asking(tmp_path, monkeypatch, capsys):
    calls = _flash_env(monkeypatch, tmp_path, rc=0)
    monkeypatch.setattr(cli.output, "terminal", lambda: False)
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path)), yes=True), ask_secret=_secret("password1", "password1")) == 0
    assert calls and "[y/N]" not in capsys.readouterr().out


def test_a_lone_board_that_answers_as_the_panel_is_never_asked_about(tmp_path, monkeypatch, capsys):
    calls = _flash_env(monkeypatch, tmp_path, rc=0)
    monkeypatch.setattr(reader_usb, "_answers_as_panel", lambda port: True)
    def boom(prompt):
        raise AssertionError("asked")
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path))), ask=boom, ask_secret=_secret("password1", "password1")) == 1
    assert calls == [] and "button panel" in capsys.readouterr().err


def test_an_explicit_port_still_asks_at_a_terminal(tmp_path, monkeypatch, capsys):
    calls = _flash_env(monkeypatch, tmp_path, rc=0)
    monkeypatch.setattr(cli.output, "terminal", lambda: True)
    asked = []
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path)), port="/dev/ttyACM0"),
                                ask=lambda p: asked.append(p) or "n", ask_secret=_secret("password1", "password1")) == 5
    assert len(asked) == 1 and calls == []
    assert "Write the reader firmware to /dev/ttyACM0?" in " ".join(capsys.readouterr().out.split())
    assert reader_tokens.TokenStore().list() == []
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path)), port="/dev/ttyACM0"),
                                ask=lambda p: "y", ask_secret=_secret("password1", "password1")) == 0
    assert calls[0][0] == "/dev/ttyACM0"


def test_an_explicit_port_piped_without_yes_exits_2_with_yes_writes(tmp_path, monkeypatch, capsys):
    calls = _flash_env(monkeypatch, tmp_path, rc=0)
    monkeypatch.setattr(cli.output, "terminal", lambda: False)
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path)), port="/dev/ttyACM0"),
                                ask_secret=_secret("password1", "password1")) == 2
    assert calls == [] and "--yes" in capsys.readouterr().err and reader_tokens.TokenStore().list() == []
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path)), port="/dev/ttyACM0", yes=True),
                                ask_secret=_secret("password1", "password1")) == 0 and calls[0][0] == "/dev/ttyACM0"


def test_a_port_that_answers_as_the_panel_is_refused_first_exit_2(tmp_path, monkeypatch, capsys):
    """The scan checked a lone board's HELLO; a named --port gets the same check, before any question or token."""
    calls = _flash_env(monkeypatch, tmp_path, rc=0, readers=2)
    monkeypatch.setattr(reader_usb, "_answers_as_panel", lambda port: port == "/dev/ttyACM0")
    def boom(prompt):
        raise AssertionError("asked")
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path)), port="/dev/ttyACM0", yes=True), ask=boom,
                                ask_secret=boom) == 2
    err = " ".join(capsys.readouterr().err.split())
    assert calls == [] and reader_tokens.TokenStore().list() == []
    assert err.startswith("Error: /dev/ttyACM0 answers as the intake station's button panel") and "use one of: /dev/ttyACM1" in err


def test_an_empty_port_is_an_error_exit_2(tmp_path, monkeypatch, capsys):
    calls = _flash_env(monkeypatch, tmp_path, rc=0)
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path)), port="", yes=True), ask_secret=_secret("password1", "password1")) == 2
    assert calls == [] and "--port needs" in capsys.readouterr().err


def test_a_port_written_with_dots_is_the_board_found(tmp_path, monkeypatch):
    calls = _flash_env(monkeypatch, tmp_path, rc=0, readers=2)
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path)), port="/dev/../dev/ttyACM1", yes=True),
                                ask_secret=_secret("password1", "password1")) == 0 and calls[0][0] == "/dev/ttyACM1"


class _FakeSerial:
    """pyserial stand-in for the real HELLO probe: `line` is what the board says on open, b"" is silence."""
    line = b""
    fail = False
    made: list = []

    def __init__(self):
        self.closed = False
        self._lines = []
        _FakeSerial.made.append(self)

    def open(self):
        if _FakeSerial.fail:
            raise OSError("busy")
        if _FakeSerial.line:
            self._lines.append(_FakeSerial.line + b"\r\n")

    def readline(self):
        return self._lines.pop(0) if self._lines else b""

    def write(self, data):
        pass

    def close(self):
        self.closed = True


@pytest.fixture
def fake_serial(monkeypatch):
    import types
    from spoolwarden.station import panel
    monkeypatch.setitem(sys.modules, "serial", types.SimpleNamespace(Serial=_FakeSerial))
    clock = iter(x * 0.5 for x in range(10000))              # the 3 s wait for a HELLO passes without waiting
    monkeypatch.setattr(panel, "time", types.SimpleNamespace(time=lambda: next(clock)))
    _FakeSerial.line, _FakeSerial.fail, _FakeSerial.made = b"", False, []
    return _FakeSerial


def test_the_real_probe_sees_a_panel_hello_and_closes_the_port(fake_serial):
    fake_serial.line = b"HELLO intake-panel 9 esp32c3"
    assert reader_usb._answers_as_panel("/dev/ttyACM0") is True
    assert fake_serial.made[0].closed


def test_the_real_probe_says_no_to_silence_and_to_an_open_error(fake_serial):
    assert reader_usb._answers_as_panel("/dev/ttyACM0") is False
    fake_serial.fail = True
    assert reader_usb._answers_as_panel("/dev/ttyACM0") is False


def test_the_real_probe_says_no_without_pyserial(monkeypatch):
    monkeypatch.setitem(sys.modules, "serial", None)         # import serial raises ImportError
    assert reader_usb._answers_as_panel("/dev/ttyACM0") is False


def test_ctrl_c_at_the_prompt_flashes_nothing(tmp_path, monkeypatch, capsys):
    def interrupt(prompt):
        raise KeyboardInterrupt
    assert "Nothing was flashed" in _refused(monkeypatch, tmp_path, capsys, ask=interrupt).out


def test_the_station_is_stopped_around_the_probe_and_the_flash_and_restarted_after(tmp_path, monkeypatch):
    log = []
    def run(cmd, check=False, timeout=None, **kwargs):
        log.append(cmd[1])
        return subprocess.CompletedProcess(cmd, 0)
    real = reader_usb._station_stopped
    monkeypatch.setattr(reader_usb, "_station_stopped", lambda: real(run))
    _flash_env(monkeypatch, tmp_path, rc=0)                  # makes _is_root true
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    monkeypatch.setattr(reader_usb, "_answers_as_panel", lambda port: log.append("probe") or False)
    monkeypatch.setattr(rs, "flash", lambda *a, **k: log.append("flash") or 0)
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path))), ask=lambda p: "y",
                                ask_secret=_secret("password1", "password1")) == 0
    assert log == ["is-active", "stop", "probe", "start", "is-active", "is-active", "stop", "flash", "start", "is-active"]


def test_the_station_is_started_again_when_the_block_fails(monkeypatch):
    log = []
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    def run(cmd, check=False, timeout=None, **kwargs):
        log.append(cmd[1])
        return subprocess.CompletedProcess(cmd, 0)
    with pytest.raises(KeyboardInterrupt):
        with reader_usb._station_stopped(run):
            raise KeyboardInterrupt
    assert log == ["is-active", "stop", "start", "is-active"]


def _systemctl(monkeypatch, stop_rc=0, active_rc=0, stop_exc=None, active_exc=None):
    """A root run with systemd, and a fake systemctl: returns the log of its verbs."""
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    log = []
    def run(cmd, check=False, timeout=None, **kwargs):
        assert timeout, "every systemctl call needs a timeout"
        log.append(cmd[1])
        exc = {"stop": stop_exc, "is-active": active_exc}.get(cmd[1])
        if exc:
            raise exc
        return subprocess.CompletedProcess(cmd, {"stop": stop_rc, "is-active": active_rc}.get(cmd[1], 0))
    return run, log


@pytest.mark.parametrize("kw", [dict(stop_rc=1), dict(stop_exc=OSError("denied")),
                                dict(stop_exc=subprocess.TimeoutExpired("systemctl", 60)),
                                dict(active_exc=subprocess.TimeoutExpired("systemctl", 15))])
def test_a_station_that_cannot_be_stopped_refuses_the_block(monkeypatch, kw):
    run, log = _systemctl(monkeypatch, **kw)
    ran = []
    with pytest.raises(reader_usb._StationBusy, match="Nothing was flashed"):
        with reader_usb._station_stopped(run):
            ran.append(1)
    assert ran == [] and "start" not in log[:2]


def test_a_failed_stop_restarts_what_was_running(monkeypatch):
    run, log = _systemctl(monkeypatch, stop_rc=1)
    with pytest.raises(reader_usb._StationBusy):
        with reader_usb._station_stopped(run):
            pass
    assert log == ["is-active", "stop", "start", "is-active"]


def test_a_service_that_is_not_loaded_is_fine_and_missing_systemctl_is_skipped(monkeypatch):
    run, log = _systemctl(monkeypatch, stop_rc=5, active_rc=3)
    with reader_usb._station_stopped(run):
        log.append("body")
    assert log == ["is-active", "list-jobs", "stop", "body"]
    run, log = _systemctl(monkeypatch, active_exc=FileNotFoundError("systemctl"))
    with reader_usb._station_stopped(run):
        log.append("body")
    assert log == ["is-active", "body"]


def test_without_root_it_says_the_service_is_not_stopped(monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_is_root", lambda: False)
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    def run(*a, **k):
        raise AssertionError("systemctl called")
    with reader_usb._station_stopped(run):
        pass
    assert "not root" in capsys.readouterr().err


def test_a_start_that_fails_is_reported_not_raised(monkeypatch, capsys):
    run, log = _systemctl(monkeypatch)
    real = run
    def flaky(cmd, check=False, timeout=None, **kwargs):
        if cmd[1] == "start":
            raise subprocess.TimeoutExpired("systemctl", 60)
        return real(cmd, check, timeout)
    with reader_usb._station_stopped(flaky) as late:
        pass
    assert late and "still starting" in capsys.readouterr().err


def _slow_station(monkeypatch, late_starts: int) -> tuple[list[str], list[str]]:
    """A station whose first `late_starts` starts run past the wait and leave it starting. Answers the verbs asked
    and the unit's states, the last being the current one."""
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(cli.context, "_no_systemd", lambda: False)
    log: list[str] = []                 # the systemctl verbs
    state = ["active"]                  # what the unit has been
    left = [late_starts]                # starts still to run out
    def run(cmd, check=False, timeout=None, **kwargs):
        log.append(cmd[1])
        if cmd[1] == "stop":
            state.append("inactive")
        if cmd[1] == "start":
            if left[0]:
                left[0] -= 1
                state.append("activating")
                raise subprocess.TimeoutExpired(cmd, timeout)
            state.append("active")
        code = 3 if cmd[1] == "is-active" and state[-1] != "active" else 0
        return subprocess.CompletedProcess(cmd, code, stdout=state[-1] + "\n")
    monkeypatch.setattr(reader_usb, "_station_stopped", lambda real=reader_usb._station_stopped: real(run))
    return log, state


@pytest.mark.parametrize("given", [False, True])            # a secrets.h made earlier, or made by this run
@pytest.mark.parametrize("late_starts,code", [(1, 0), (2, output.FAILED)])
def test_a_station_still_starting_after_the_board_question_is_started_again_after_the_flash(
        tmp_path, monkeypatch, capsys, given: bool, late_starts: int, code: int):
    _flash_env(monkeypatch, tmp_path, rc=0)
    log, state = _slow_station(monkeypatch, late_starts)
    monkeypatch.setattr(reader_usb, "_answers_as_panel", lambda port: False)
    extra = {}                          # the arguments of the earlier secrets.h
    if given:
        secrets = tmp_path / "secrets.h"
        secrets.write_text("x")
        extra["secrets"] = str(secrets)
    args = _args(source=str(_source(tmp_path)), port="/dev/ttyACM0", **extra)
    assert cmd_reader.cmd_reader_setup(args, ask=lambda p: "y", ask_secret=_secret("password1", "password1")) == code
    assert log == ["is-active", "stop", "start", "is-active", "stop", "start"] + ["is-active"] * (code == 0)
    assert state[-1] == ("active" if code == 0 else "activating")
    assert f"{hostlayout.STATION_UNIT} is still starting" in capsys.readouterr().err


def _unit(monkeypatch, state: str, jobs: str = "", start_rc: int = 0, after: str = "active") -> tuple[list[str], list[str]]:
    """A station in `state` with the queued `jobs`; a start ends with `start_rc` and leaves it `after`. Answers the
    verbs asked and the unit's states, the last being the current one."""
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(cli.context, "_no_systemd", lambda: False)
    log: list[str] = []                 # the systemctl verbs
    states = [state]                    # what the unit has been
    def run(cmd, check=False, timeout=None, **kwargs):
        log.append(cmd[1])
        out, code = "", 0
        if cmd[1] == "is-active":
            out, code = states[-1] + "\n", 0 if states[-1] == "active" else 3
        elif cmd[1] == "list-jobs":
            out = jobs
        elif cmd[1] == "stop":
            states.append("inactive")
        elif cmd[1] == "start":
            code = start_rc
            states.append(after)
        return subprocess.CompletedProcess(cmd, code, stdout=out)
    monkeypatch.setattr(reader_usb, "_station_stopped", lambda _run=None, real=reader_usb._station_stopped: real(run))
    return log, states


@pytest.mark.parametrize("job", ["start", "restart"])
def test_a_station_waiting_with_a_queued_start_is_started_again(monkeypatch, job: str):
    log, states = _unit(monkeypatch, "inactive", jobs=f"12 {hostlayout.STATION_UNIT} {job} waiting\n")
    with reader_usb._station_stopped() as late:
        pass
    assert states[-1] == "active" and late == [] and "start" in log


@pytest.mark.parametrize("jobs", ["", f"12 {hostlayout.STATION_UNIT} stop running\n"])
def test_a_station_stopped_on_purpose_stays_off(monkeypatch, capsys, jobs: str):
    log, states = _unit(monkeypatch, "inactive", jobs=jobs)
    with reader_usb._station_stopped() as late:
        pass
    assert states[-1] == "inactive" and late == [] and "start" not in log
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("start_rc,after,words", [
    (1, "inactive", "did not start again (systemctl exit 1)"),
    (0, "failed", "is not running again (failed)"),
])
def test_a_station_that_does_not_run_again_is_said_by_name_and_fails(tmp_path, monkeypatch, capsys, start_rc: int,
                                                                     after: str, words: str):
    _flash_env(monkeypatch, tmp_path, rc=0)
    _unit(monkeypatch, "active", start_rc=start_rc, after=after)
    args = _args(source=str(_source(tmp_path)), port="/dev/ttyACM0")
    assert cmd_reader.cmd_reader_setup(args, ask=lambda p: "y",
                                       ask_secret=_secret("password1", "password1")) == output.FAILED
    printed = capsys.readouterr()
    (token,) = reader_tokens.TokenStore().list()        # the flash worked: the reader holds it
    assert f"Reader token {token['id']} " in printed.out and f"tag-reader revoke {token['id']}" in printed.out
    assert "Flashed." in printed.out and "Buzzer:" in printed.out
    said = " ".join(printed.err.split())
    assert f"{hostlayout.STATION_UNIT} {words}" in said
    assert f"sudo systemctl start {hostlayout.STATION_UNIT}" in said


def test_a_start_that_failed_at_the_board_question_still_fails_the_command(tmp_path, monkeypatch, capsys):
    _flash_env(monkeypatch, tmp_path, rc=0)
    codes = [1, 0]                      # the exit codes of the two starts
    real = reader_usb._station_stopped
    log, states = _unit(monkeypatch, "active")
    def run(cmd, check=False, timeout=None, **kwargs):
        if cmd[1] == "start":
            code = codes.pop(0)
            states.append("active" if code == 0 else "failed")
            return subprocess.CompletedProcess(cmd, code)
        return subprocess.CompletedProcess(cmd, 0 if states[-1] == "active" else 3, stdout=states[-1] + "\n")
    monkeypatch.setattr(reader_usb, "_station_stopped", lambda: real(run))
    args = _args(source=str(_source(tmp_path)), port="/dev/ttyACM0")
    assert cmd_reader.cmd_reader_setup(args, ask=lambda p: "y",
                                       ask_secret=_secret("password1", "password1")) == output.FAILED
    assert states[-1] == "active" and f"sudo systemctl start {hostlayout.STATION_UNIT}" in capsys.readouterr().err


def test_a_station_late_at_the_board_question_and_failed_by_the_flash_is_started(tmp_path, monkeypatch, capsys):
    _flash_env(monkeypatch, tmp_path, rc=0)
    log, state = _slow_station(monkeypatch, 1)
    monkeypatch.setattr(reader_usb, "_answers_as_panel", lambda port: False)
    answers = _secret("password1", "password1")
    def ask_secret(prompt):             # between the board question and the flash
        state.append("failed")
        return answers(prompt)
    args = _args(source=str(_source(tmp_path)), port="/dev/ttyACM0")
    assert cmd_reader.cmd_reader_setup(args, ask=lambda p: "y", ask_secret=ask_secret) == 0
    assert state[-1] == "active" and log.count("start") == 2


def test_a_lone_board_is_not_probed_or_flashed_when_the_station_will_not_stop(tmp_path, monkeypatch, capsys):
    calls = _flash_env(monkeypatch, tmp_path, rc=0)
    run, log = _systemctl(monkeypatch, stop_rc=1)
    monkeypatch.setattr(reader_usb, "_station_stopped", lambda real=reader_usb._station_stopped: real(run))
    monkeypatch.setattr(reader_usb, "_answers_as_panel", lambda port: log.append("probe"))
    def boom(prompt):
        raise AssertionError("asked")
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path))), ask=boom, ask_secret=_secret("password1", "password1")) == 1
    assert "probe" not in log and calls == [] and reader_tokens.TokenStore().list() == []
    assert "could not stop" in capsys.readouterr().err


def test_with_a_port_a_station_that_will_not_stop_makes_no_token(tmp_path, monkeypatch, capsys):
    calls = _flash_env(monkeypatch, tmp_path, rc=0)
    run, log = _systemctl(monkeypatch, stop_exc=OSError("denied"))
    monkeypatch.setattr(reader_usb, "_station_stopped", lambda real=reader_usb._station_stopped: real(run))
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path)), port="/dev/ttyACM0"),
                                ask_secret=_secret("password1", "password1")) == 1
    err = capsys.readouterr().err
    assert calls == [] and reader_tokens.TokenStore().list() == []
    assert "could not stop" in err and "token" not in err        # the probe stops it first: no token was made


def test_source_with_yes_and_several_boards_stops_and_names_port(tmp_path, monkeypatch, capsys):
    calls = _flash_env(monkeypatch, tmp_path, rc=0, readers=2)
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path)), yes=True), ask_secret=_secret("password1", "password1")) == 2
    assert "--port /dev/ttyACM0" in " ".join(capsys.readouterr().err.split()) and calls == []


def test_source_port_that_is_no_found_board_flashes_nothing(tmp_path, monkeypatch, capsys):
    calls = _flash_env(monkeypatch, tmp_path, rc=0, readers=2)
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path)), port="/dev/ttyUSB0", yes=True),
                                ask_secret=_secret("password1", "password1")) == 2
    err = " ".join(capsys.readouterr().err.split())
    assert "/dev/ttyUSB0" in err and "use one of: /dev/ttyACM0, /dev/ttyACM1." in err and calls == []
    assert cmd_reader.cmd_reader_setup(_args(source=str(_source(tmp_path)), port="/dev/ttyACM1", yes=True),
                                ask_secret=_secret("password1", "password1")) == 0 and calls[0][0] == "/dev/ttyACM1"


def test_the_buzzer_options_read_bare_buzzer_and_buzzer_with_driver_board_everywhere():
    root = Path(cli.__file__).resolve().parents[3]
    texts = __import__("json").loads((root / "strings" / "en.json").read_text(encoding="utf-8"))
    assert texts["flash_buzzer_high"] == "Bare buzzer" and texts["flash_buzzer_older"] == "Buzzer with driver board"
    for rel in ("strings/strings.js", "server/spoolwarden/shared_static/strings.js",
                "android/app/src/main/res/values/strings.xml"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "Bare buzzer" in text and "Buzzer with driver board" in text, rel
        assert "Older 3-pin" not in text and "the build in the parts list" not in text, rel
    for rel in (*(str(p.relative_to(root)) for p in sorted((root / "server/spoolwarden/cli").rglob("*.py"))),
                "server/spoolwarden/reader_setup.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "3-pin" not in text and "MOSFET" not in text, rel
    assert any("a [b]are buzzer" in p.read_text(encoding="utf-8")
               for p in (root / "server/spoolwarden/cli").rglob("*.py"))


def test_default_ota_pubkey_precedence_and_home_settings(hub, tmp_path, monkeypatch):
    opt = tmp_path / "opt"
    (opt / "resources" / "reader").mkdir(parents=True)
    (tmp_path / "etc").mkdir(parents=True, exist_ok=True)
    (tmp_path / "etc" / "cert.pem").write_text(hub, encoding="ascii")
    monkeypatch.setattr(rs.config, "paths", lambda: types.SimpleNamespace(
        etc=tmp_path / "etc", opt=opt, state=tmp_path / "state", web=tmp_path / "web",
    ))
    monkeypatch.setattr(rs, "hub_ip", lambda: "192.0.2.10")
    assert rs.default_ota_pubkey() is None
    assert "ota_key" not in rs.home_settings()

    (opt / "resources" / "reader" / "ota.pub").write_text(KEY, encoding="utf-8")
    assert rs.default_ota_pubkey() == KEY
    assert rs.home_settings()["ota_key"] == KEY

    # etc/reader-ota.pub takes precedence over opt/resources/reader/ota.pub
    other = KEY.replace("A", "B", 1)
    (tmp_path / "etc" / "reader-ota.pub").write_text(other, encoding="utf-8")
    assert rs.default_ota_pubkey() == other


def test_cli_reader_setup_falls_back_to_default_ota_pubkey(tmp_path, monkeypatch, capsys):
    out = tmp_path / "secrets.h"
    tok = tmp_path / "tok"
    tok.write_text(TOKEN + "\n", encoding="utf-8")
    monkeypatch.setattr(rs, "default_ota_pubkey", lambda: KEY)
    assert cmd_reader.cmd_reader_setup(_args(out=str(out), token_file=str(tok)), ask_secret=_secret("password1", "password1")) == 0
    assert KEY in out.read_text(encoding="utf-8")
    assert "without --ota-pubkey" not in capsys.readouterr().out


def test_the_board_question_forgets_what_an_earlier_flash_left(monkeypatch):
    log, states = _unit(monkeypatch, "inactive")        # stopped on purpose
    monkeypatch.setattr(reader_usb, "_answers_as_panel", lambda port: False)
    reader_usb._owed.append(hostlayout.STATION_UNIT)
    reader_usb._failed.append(hostlayout.STATION_UNIT)
    assert reader_usb._refuse_panel_board("/dev/ttyACM0", True, []) is None
    with reader_usb._station_stopped() as late:
        pass
    assert late == [] and "start" not in log and states[-1] == "inactive"


def test_a_station_stopped_by_the_owner_after_a_good_start_stays_off(monkeypatch):
    log, states = _unit(monkeypatch, "active")
    with reader_usb._station_stopped():
        pass
    states.append("inactive")           # the owner stops it
    with reader_usb._station_stopped():
        pass
    assert log.count("start") == 1 and states[-1] == "inactive"
