"""A missing master key, fourth round: a refusal that changes nothing, read from whole applies in a process without
the database client; a server whose CA has no copy yet; and `status` once Enterprise was switched off again."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from spoolwarden import config, hostlayout, modules
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store import server_ca
from spoolwarden.enterprise.store.restore import situation
from test_enterprise_pg_remote_hub import NAMES, _start_server, _write_hub_files
from test_w01_cli_credentials import posix
from test_w01_keys_r3 import IMPORTS, MISSING, PG_KEY, _put_key, bare, fake_creds, installed_hub  # noqa: F401

REPO = Path(__file__).resolve().parents[2]      # the repository: install/ holds the unit files an apply copies
RUNNING = (hostlayout.HUB_UNIT, hostlayout.WEB_UNIT)     # what runs on the stand-in Hub before the apply

# `spoolwarden ...` in a process that cannot import psycopg until pip fetched it. subprocess.run stands in for every
# host command (systemctl, apt, pip) and writes each to LOG.
PROGRAM = '''import importlib.machinery, json, os, shutil, subprocess, sys
from functools import partial
from pathlib import Path
import psycopg
real = Path(psycopg.__file__).parent
for name in [n for n in sys.modules if n.split(".")[0] == "psycopg"]:
    del sys.modules[name]
work = Path(os.environ["R4_WORK"])


class NoClient:
    def find_spec(self, name, path=None, target=None):
        if name != "psycopg":
            return None
        for folder in sys.path:
            if os.path.exists(os.path.join(folder, ".client-here")):
                return importlib.machinery.PathFinder.find_spec(name, [folder])
        raise ModuleNotFoundError("No module named 'psycopg'", name=name)


def install(folder):
    folder.mkdir(exist_ok=True)
    (folder / ".client-here").write_text("")
    (folder / "psycopg").symlink_to(real)


def host(cmd, *args, **kwargs):
    words = [str(c) for c in cmd]
    with open(work / "log", "a") as log:
        log.write(json.dumps(words) + "\\n")
    code = 0
    if "--target" in words:
        install(Path(words[words.index("--target") + 1]))
    elif "--require-hashes" in words:         # the packages step, into the program itself
        install(work / "program")
        sys.path.append(str(work / "program"))
    elif words[:4] == ["env", "LC_ALL=C", "dpkg", "-s"]:      # no package is installed yet
        return subprocess.CompletedProcess(cmd, 1, "", f"package '{words[4]}' is not installed")
    elif words[:2] == ["systemctl", "is-active"]:
        code = 0 if words[-1] in os.environ["R4_RUNNING"].split() else 3
    elif words[0] == "apt-get" and (work / "later.xml").exists():     # the server changes while the apply runs
        shutil.copy(work / "later.xml", Path(os.environ["SPOOLWARDEN_ETC"]) / "enterprise" / "database.xml")
    if code and kwargs.get("check"):
        raise subprocess.CalledProcessError(code, cmd)
    empty = "" if kwargs.get("text") or kwargs.get("universal_newlines") else b""
    return subprocess.CompletedProcess(cmd, code, empty, empty)


sys.meta_path.insert(0, NoClient())
from spoolwarden import apply, cli
from spoolwarden.cli import context
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store.restore import situation
cli._is_root = context._is_root = secrets_store._is_root = context._require_root = lambda: True
situation.database_trace = lambda connect=None: ""
subprocess.run = host
apply.execute = partial(apply.execute, root=work / "root", resources=Path(os.environ["R4_RESOURCES"]))
raise SystemExit(cli.main(sys.argv[1:]))
'''


class Run:
    """One command of the Hub in its own process, and what it asked of the host."""

    def __init__(self, work: Path, *args: str):
        script = work / "program.py"
        script.write_text(PROGRAM, encoding="utf-8")
        env = {**os.environ, "R4_WORK": str(work), "R4_RUNNING": " ".join(RUNNING), "TMPDIR": str(work / "tmp"),
               "R4_RESOURCES": str(REPO / "install"),
               "PYTHONPATH": os.pathsep.join(map(str, IMPORTS))}
        done = subprocess.run([sys.executable, str(script), *args], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=240)
        self.code, self.said = done.returncode, " ".join((done.stdout + done.stderr).split())     # unwrapped
        log = work / "log"
        self.asked = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def changes(self) -> list[list[str]]:
        """The host commands that change something."""
        return [c for c in self.asked
                if c[0] != "systemctl" or c[1] not in ("is-active", "is-enabled", "show", "cat")]


@pytest.fixture
def servers(bare, fake_creds, request, monkeypatch, tmp_path):
    """Two own servers of a home Hub: database.xml names the empty one, `held` is the text naming the one that holds
    sealed values."""
    import psycopg
    import sw_epg
    import sw_pg

    monkeypatch.setattr(situation, "database_trace", lambda connect=None: "")
    cluster = request.getfixturevalue("pg_cluster")
    held = request.getfixturevalue("pg_db")
    with monkeypatch.context() as patch:
        patch.setenv("SPOOLWARDEN_SECRETS_KEY", sw_epg.TEST_KEY)
        with psycopg.connect(cluster.conninfo(dbname=held, user="postgres"), autocommit=True) as connection:
            sw_epg.fill(connection)
    with psycopg.connect(cluster.conninfo(dbname="postgres", user="postgres"), autocommit=True) as connection:
        connection.execute(f"CREATE DATABASE {held}_bare")
    xml = config.paths().etc / "enterprise" / "database.xml"
    sw_pg.write_database_xml(config.paths().etc, cluster, held)
    text = xml.read_text(encoding="utf-8")
    xml.unlink()
    sw_pg.write_database_xml(config.paths().etc, cluster, f"{held}_bare")
    work = tmp_path / "work"
    (work / "tmp").mkdir(parents=True)
    (work / "root").mkdir()
    return work, xml, text


def _save(**on) -> None:
    """A home Hub's saved settings, with the built-in inventory."""
    cfg = {"modules": {"server": True, **on}}
    modules.choose_inventory(cfg, {"server"}, {})
    config.save(cfg)


def _enterprise_saved() -> bool:
    return bool((config.load().get("modules") or {}).get("enterprise"))


def _files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.rglob("*"))


@posix
def test_a_server_with_sealed_values_is_refused_before_anything_changes(servers):
    work, xml, held = servers
    xml.write_text(held, encoding="utf-8")
    _save()
    settings = config.paths().etc / "config.json"
    before = settings.read_bytes()
    run = Run(work, "modules", "enable", "enterprise", "--yes")
    assert run.code == 1 and "the database holds" in run.said, run.said
    assert [c for c in run.changes() if "--target" not in c] == [], run.said
    assert len(run.changes()) == 1 and "--no-cache-dir" in run.changes()[0]
    assert settings.read_bytes() == before and not _files(work / "root")
    assert not list((work / "tmp").glob("spoolwarden-client-*"))     # the client's folder went with the refusal
    assert not secrets_store.key_here()


@posix
def test_a_switch_saved_before_the_refused_apply_is_taken_back(servers):
    work, xml, held = servers
    xml.write_text(held, encoding="utf-8")
    _save(enterprise=True)    # as the page saves it before its job
    run = Run(work, "modules", "apply")
    assert run.code == 1 and "the database holds" in run.said, run.said
    assert [c for c in run.changes() if "--target" not in c] == [], run.said
    assert not _enterprise_saved() and not _files(work / "root")


@posix
def test_a_late_refusal_starts_what_ran_and_saves_enterprise_off(servers):
    work, xml, held = servers
    (work / "later.xml").write_text(held, encoding="utf-8")
    _save()
    run = Run(work, "modules", "enable", "enterprise", "--yes")
    assert run.code == 1 and "the database holds" in run.said, run.said
    steps = [" ".join(c) for c in run.asked]
    asked = next(i for i, s in enumerate(steps) if "--target" in s)
    package = next(i for i, s in enumerate(steps) if s.startswith("apt-get ") and " install " in s)
    deps = next(i for i, s in enumerate(steps) if "--require-hashes" in s and "--target" not in s)
    assert asked < package < deps, steps      # the question first, then the steps of the apply
    for unit in RUNNING:
        assert f"systemctl start {unit}" in steps[deps:], steps
    assert not _enterprise_saved()
    assert not secrets_store.key_here()


@posix
def test_a_server_is_asked_with_the_named_ca_before_the_copy_is_made(pg_cluster, tmp_path, request,  # noqa: F811
                                                                    bare, monkeypatch):
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True)
    server = _start_server(pg_cluster, tmp_path, request, "cert", NAMES["own"])
    _write_hub_files(server, config.paths().etc)
    assert server_ca.problem() == "missing"
    secrets_store.check_may_make_key(root=bare / "root")     # an empty server: a key may be made
    assert server_ca.problem() == "missing"                  # asking writes no copy


@posix
@pytest.mark.parametrize("installed_hub", [("split", "credential", "no-trace"), ("split", "file", "no-trace")],
                         ids=["credential", "file"], indirect=True)
def test_status_with_sudo_names_the_lost_key_after_enterprise_was_switched_off(installed_hub):
    config.save({"modules": {"enterprise": False}})      # the switch off took the units' drop-ins, the data stayed
    assert MISSING in installed_hub.status("sudo").get("hub.master-key", "")
    assert installed_hub.status("user") == {}
    os.chmod(installed_hub.tmp / "credstore", 0o700)      # the stand-in closes it, as /etc/credstore.encrypted is
    _put_key("credential" if secrets_store.credential_path().exists() else "file", PG_KEY)
    assert installed_hub.status("sudo") == {}
