"""A missing master key, third round: what `status` says, run through the installed command, and an own PostgreSQL
server on the apply that turns Enterprise on."""
import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from spoolwarden import apply, config, datastore_mode, perms
from spoolwarden.apply import systemd_units
from spoolwarden.enterprise import key_anew, secrets_store
from spoolwarden.enterprise.store.restore import situation
from test_cli_wrapper_routing import WRAPPER
from test_uninstall_pg_leftovers import Machine
from test_w01_cli_credentials import posix
from test_w01_keys import fake_creds as _fake_creds, hub as _bare  # noqa: F401 - fixtures

bare = _bare                # a Hub folder with no database and no key
fake_creds = _fake_creds    # systemd-creds as a stand-in
TESTS = Path(__file__).resolve().parent     # server/tests
# what the commands started here import: the Hub, the test plugins and the record hook for child processes
IMPORTS = [TESTS / "datastore_harness", TESTS.parent, TESTS.parent.parent / "tools" / "testenv_plugin"]
PG_KEY = b"\x00" * 32       # the key sw_epg seals its rows with (TEST_KEY)
OTHER_KEY = b"o" * 32       # a key that opens none of them
BASH = "/bin/bash"          # the shell that runs the wrapper

# The installed program, as root or as the service user. Root is stood in for: the credential folder is closed to
# everyone else, as /etc/credstore.encrypted is, and systemd-creds is a stand-in.
PROGRAM = '''import os, sys
from pathlib import Path
from spoolwarden import cli
from spoolwarden.apply import systemd_units
from spoolwarden.cli import context
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.auth import helper_client

root = os.environ.get("FAKE_UID", "0") == "0"
os.chmod(os.environ["SPOOLWARDEN_CREDSTORE"], 0o700 if root else 0)
context._is_root = secrets_store._is_root = helper_client.root_process = lambda: root
secrets_store.credentials_supported = lambda: True
secrets_store._systemd_creds = lambda args, data=None: (
    b"FAKECRED:" + data if args[0] == "encrypt" else Path(args[2]).read_bytes()[len(b"FAKECRED:"):])
systemd_units.ENTERPRISE_KEY_DROPIN = os.environ["R3_DROPIN"]
raise SystemExit(cli.main(sys.argv[1:]))
'''

# spoolwarden.cli_credentials, with the unit's text and what needs a real root stood in for
CREDENTIALS = '''import os, pwd, sys, tempfile
from pathlib import Path
from spoolwarden import cli_credentials as c
from spoolwarden.enterprise import secrets_store

line = f"LoadCredentialEncrypted=enterprise_master_key:{secrets_store.credential_path()}\\n"
c.unit_text = lambda *_unit: "[Service]\\n" + (line if os.environ["R3_KIND"] == "credential" else "")
c._decrypt = lambda name, path: Path(path).read_bytes()[len(b"FAKECRED:"):]


def mount(files, uid, gid):
    folder = Path(tempfile.mkdtemp(dir=os.environ["R3_RUN"]))
    for name, content in files.items():
        (folder / name).write_bytes(content)
    return folder


c.mount_credentials = mount
pwd.getpwnam = lambda name: pwd.getpwuid(os.getuid())
raise SystemExit(c.main(sys.argv[1:]))
'''


def _script(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(0o755)


class Installed:
    """The command wrapper with the real program behind it."""

    def __init__(self, tmp: Path, kind: str):
        self.tmp = tmp
        stubs = tmp / "stubs"
        (tmp / "run").mkdir(exist_ok=True)
        (stubs / "opt" / "venv" / "bin").mkdir(parents=True)
        (stubs / "program.py").write_text(PROGRAM, encoding="utf-8")
        (stubs / "credentials.py").write_text(CREDENTIALS, encoding="utf-8")
        self.program = stubs / "fk"
        _script(self.program, f'#!/bin/sh\nexec "{sys.executable}" "{stubs / "program.py"}" "$@"\n')
        _script(stubs / "opt" / "venv" / "bin" / "python",     # the wrapper's `-I -m spoolwarden.cli_credentials`
                f'#!/bin/sh\nshift 3\nexec "{sys.executable}" "{stubs / "credentials.py"}" "$@"\n')
        for name, body in (("id", '[ "$1" = -u ] && echo "${FAKE_UID:-0}" || echo hub'),
                           ("runuser", 'while [ "$1" != -- ]; do shift; done; shift; FAKE_UID=999 exec "$@"'),
                           ("getent", "exit 2"), ("systemctl", "exit 1"), ("pgrep", "exit 1")):
            _script(stubs / name, f"#!/bin/sh\n{body}\n")
        enterprise = config.paths().etc / "enterprise"
        enterprise.mkdir(parents=True, exist_ok=True)
        text = WRAPPER.read_text(encoding="utf-8")
        # the wrapper finds the Hub's settings folder beside the station's, which is not there
        for name, value in (("BIN", self.program), ("STATION_DIR", f"{config.paths().etc}-station"),
                            ("KIT_OPT", stubs / "opt"), ("MODE_RECORD", datastore_mode.record_path())):
            text, found = re.subn(rf"(?m)^{name}=.*$", f"{name}={value}", text)
            assert found == 1, name
        self.wrapper = stubs / "wrapper.sh"
        _script(self.wrapper, text)
        # what the commands get besides the test's own settings
        self.env = {"PATH": f"{stubs}:{os.environ['PATH']}", "PYTHONPATH": os.pathsep.join(map(str, IMPORTS)),
                    "R3_DROPIN": systemd_units.ENTERPRISE_KEY_DROPIN, "R3_KIND": kind, "R3_RUN": str(tmp / "run")}

    def status(self, how: str) -> dict[str, str]:
        """{row key: text} of the master key's rows. how: "sudo" (the command, as root), "user" (the command, as an
        account that is not root), "root" (the program itself, as root)."""
        command = [str(self.program)] if how == "root" else [BASH, str(self.wrapper)]
        env = {**os.environ, **self.env, "FAKE_UID": "999" if how == "user" else "0"}
        done = subprocess.run([*command, "--json", "status"], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=240)
        try:
            out = json.loads(done.stdout)
        except ValueError:
            pytest.fail(f"no status: rc {done.returncode}\n{done.stdout}\n{done.stderr}")
        return dict(_key_rows(out))


def _key_rows(node):
    if isinstance(node, dict):
        if str(node.get("key", "")).startswith(("hub.master-key", "hub.secrets-")):
            yield node["key"], node.get("text", "")
        node = list(node.values())
    if isinstance(node, list):
        for one in node:
            yield from _key_rows(one)


def _record(mode: str) -> None:
    datastore_mode.record_path().write_bytes(datastore_mode.render(
        datastore_mode.Record(mode=mode, changed_at="2026-01-01T00:00:00Z", release="test")))
    datastore_mode.forget_cache()


def _put_key(kind: str, key: bytes) -> None:
    held = base64.b64encode(key)
    if kind == "credential":
        secrets_store.credential_path().write_bytes(b"FAKECRED:" + held)
    else:
        secrets_store._write_root_file(secrets_store._master_key_path(), held, 0o640)


@pytest.fixture
def installed_hub(bare, monkeypatch, request):
    """A Hub with Enterprise on: `request.param` is (mode, how the key is kept, what became of it)."""
    mode, kind, state = request.param
    monkeypatch.setattr(systemd_units, "ENTERPRISE_KEY_DROPIN", str(bare / "root") + "/{unit}.d/30-key.conf")
    config.save({"modules": {"enterprise": True}})
    if mode == "pg":
        request.getfixturevalue("epg")
        monkeypatch.delenv("SPOOLWARDEN_SECRETS_KEY")
    else:
        _record(datastore_mode.HOME if mode == "home" else datastore_mode.LEGACY_SPLIT)
    if state != "no-trace":
        for unit in systemd_units.ENTERPRISE_KEY_UNITS:
            dropin = Path(systemd_units.ENTERPRISE_KEY_DROPIN.format(unit=unit))
            dropin.parent.mkdir(parents=True)
            dropin.write_text("[Service]\n")
    else:
        secrets_store._write_root_file(secrets_store.web_key_path(), b"x", 0o600)
    if state in ("healthy", "other"):
        _put_key(kind, OTHER_KEY if state == "other" else PG_KEY)
    try:
        yield Installed(bare, kind)
    finally:
        os.chmod(bare / "credstore", 0o700)


STOPS, MISSING = "will not start again", "is missing"    # words of the two rows of hub.master-key
# (what became of the key, what root and sudo are told: {row: a word of its text})
SEEN = {
    "healthy": {},
    "lost": {"hub.master-key": STOPS},              # the units load it, so the Hub will not start
    "no-trace": {"hub.master-key": MISSING},        # no unit loads it, the key made from it is there
    "other": {"hub.secrets-unopened": "open"},      # another key in its place
}
CASES = [(mode, kind, state) for mode in ("home", "split", "pg") for kind in ("credential", "file")
         for state in SEEN if state != "other" or mode == "pg"]     # only a database holds what another key leaves


@posix
@pytest.mark.parametrize("how", ["sudo", "root", "user"])
@pytest.mark.parametrize("installed_hub, state", [pytest.param(
    case, case[2], id="-".join(case), marks=[pytest.mark.datastore_record] if case[0] == "pg" else [])   # epg's own record
    for case in CASES], indirect=["installed_hub"])
def test_what_status_says_of_the_master_key(installed_hub, state, how):
    said = installed_hub.status(how)
    if how != "user":
        assert said.keys() == SEEN[state].keys()
        for key, word in SEEN[state].items():
            assert word in said[key]
    else:       # it cannot see the credential folder: a key it cannot look for is never called missing
        assert not any(MISSING in text for text in said.values())
        assert set(said) <= set(SEEN[state])


@posix
def test_status_takes_no_word_it_does_not_know(bare, monkeypatch):
    monkeypatch.setattr(secrets_store, "key_state", lambda: "stops")
    monkeypatch.setattr(key_anew, "_count", lambda: (0, 0, 0))
    assert [r["key"] for r in key_anew.status_rows("nonsense")] == ["hub.master-key"]
    assert key_anew.status_rows("ok:0:0:0") == []
    assert [r["key"] for r in key_anew.status_rows("ok:2:1:3")] == [
        "hub.secrets-unopened", "hub.secrets-openable", "hub.secrets-set-aside"]
    assert key_anew.status_word() == "stops:0:0:0"


@pytest.fixture(params=["empty", "holds values"])
def own_server(bare, fake_creds, request, monkeypatch):
    """A home Hub whose database.xml names a server of its own, which the Hub never used. True when it holds sealed
    values."""
    import psycopg
    import sw_epg
    import sw_pg

    held = request.param == "holds values"
    monkeypatch.setattr(systemd_units, "_no_systemd", lambda: False)     # a real run, not a dry one
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True)
    config.save({"modules": {"enterprise": True}})
    # a server that is not this host's own is not asked about a restore; the test cluster looks like the host's
    monkeypatch.setattr(situation, "database_trace", lambda connect=None: "")
    dbname = request.getfixturevalue("pg_db")
    cluster = request.getfixturevalue("pg_cluster")
    if held:
        with monkeypatch.context() as patch:
            patch.setenv("SPOOLWARDEN_SECRETS_KEY", sw_epg.TEST_KEY)
            with psycopg.connect(cluster.conninfo(dbname=dbname, user="postgres"), autocommit=True) as connection:
                sw_epg.fill(connection)
    else:       # a database as its owner made it: nothing of the Hub's in it
        dbname += "_bare"
        with psycopg.connect(cluster.conninfo(dbname="postgres", user="postgres"), autocommit=True) as connection:
            connection.execute(f"CREATE DATABASE {dbname}")
        sw_pg.write_database_xml(config.paths().etc, cluster, dbname)
    return held


def _apply(bare, *kinds: str, run=lambda *a, **k: None) -> None:
    apply.execute([apply.Action(kind) for kind in kinds], run=run, root=bare / "root")


def _made(held: bool, run) -> None:
    """The apply makes the first key on an empty server and refuses on one that holds sealed values."""
    if held:
        with pytest.raises(apply.ApplyError, match=r"the database holds \d+ value"):
            run()
        assert not secrets_store.key_here()
    else:
        run()
        assert secrets_store.key_here()


@posix
def test_an_own_server_is_asked_with_a_client_fetched_for_the_question(bare, own_server, monkeypatch):
    installed = sys.modules["psycopg"]
    monkeypatch.setitem(sys.modules, "psycopg", None)      # a home Hub does not have it

    def run(cmd, *a, **k):     # pip fetches the client
        if "--target" in cmd:
            monkeypatch.setitem(sys.modules, "psycopg", installed)

    monkeypatch.setattr(apply.executor, "_enterprise_deps", lambda ex: None)
    _made(own_server, lambda: _apply(bare, "enterprise_deps", "enterprise_key_mode", run=run))


@posix
@pytest.mark.parametrize("before, writes", [("no record", "datastore_record"), ("HOME", "datastore_recompute")])
def test_an_own_server_is_asked_after_the_apply_itself_changed_the_mode(bare, own_server, monkeypatch, before, writes):
    if before == "no record":
        datastore_mode.record_path().unlink()
        datastore_mode.forget_cache()
    real = datastore_mode.establish
    monkeypatch.setattr(datastore_mode, "establish",     # the record the Hub reads, not one under `root`
                        lambda **kwargs: real(**{**kwargs, "path": datastore_mode.record_path()}))
    _made(own_server, lambda: _apply(bare, writes, "enterprise_key_mode"))
    if not own_server:      # one that holds values is refused before the first change
        assert datastore_mode.read_mode().mode == datastore_mode.LEGACY_SPLIT


def test_a_key_file_kept_aside_is_in_the_owner_and_mode_table():
    for name in ("master.key.unusable", "master.key.unusable.1"):
        assert perms.lookup(f"etc/enterprise/{name}") is not None


@posix
def test_purge_removes_what_a_cut_key_write_left(tmp_path):
    machine = Machine(tmp_path)
    store = tmp_path / "etc/credstore"
    store.mkdir(parents=True)
    for name in ("master-key", "web-key"):
        (store / f"spoolwarden-enterprise-{name}.0123456789ab.tmp").write_text("x")
    (store / "another-program").write_text("x")
    machine.run()
    assert sorted(p.name for p in store.iterdir()) == ["another-program"]
