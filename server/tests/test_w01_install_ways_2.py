"""What a hard reset still left: an update from 0.8.2 cut in the program files, PostgreSQL package files and a cluster
left unfinished by an emptied createcluster.conf, an older database that waited for a key, half-written setup files."""
from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest

import test_w01_install_durable as durable
from test_apply_exec import Recorder
from spoolwarden import apply, config, datastore_mode, demo, envnames, safe_fs, setup_code, updates
from spoolwarden.apply import Action
from spoolwarden.apply import executor as apply_executor
from spoolwarden.enterprise.store import cluster
from spoolwarden.enterprise.store.types import ClusterInfo

host = durable.host    # the fixture that skips where install.sh cannot run in a namespace

POSIX = pytest.mark.skipif(os.name == "nt", reason="dpkg lists and owners of a Linux Hub")    # not Windows
TEMPLATE = "ssl = on\nadd_include_dir = 'conf.d'\n"    # what postgresql-common makes createcluster.conf from
PREFIXES = ("SPOOLWARDEN_", envnames.OLD_PREFIXES[1])    # both names of an environment variable


def _put(root: Path, name: str, text: str = "") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, newline="\n")
    return path


# ---------- 1: the command is this release's before a program file is touched ----------

@pytest.mark.parametrize("before", ["new", "old"])    # "old": a marked program is there
def test_the_new_command_is_on_the_disk_before_the_program_files_are_touched(host, tmp_path, monkeypatch, before):
    look = ('"-m pip install"*)\n        cmp -s /usr/local/bin/spoolwarden "$(dirname "$TRACE")/stage/install/'
            'spoolwarden-cli.sh" && echo "$m command-is-new" >> "$TRACE"')
    monkeypatch.setattr(durable, "VENV_PYTHON", durable.VENV_PYTHON.replace('"-m pip install"*)', look))
    done, trace = durable._install(tmp_path, before)
    assert done.returncode == 0, done.stdout + done.stderr
    pip = durable._where(trace, "pip ")[0]
    seen = durable._where(trace, "command-is-new")
    assert seen and seen[0] < pip, trace
    laid = durable._where(trace, "mv -f /usr/local/bin/spoolwarden.new /usr/local/bin/spoolwarden")[0]
    gone = durable._where(trace, f"rm -f {durable.MARKER} ")[0]
    assert durable._where(trace, "sync /usr/local/bin/spoolwarden.new")[0] < laid
    named = [i for i, (_marker, command) in enumerate(trace) if command == "sync /usr/local/bin"]    # the folder
    assert laid < named[0] < gone < pip, trace


# ---------- 2: what a cut leaves of the PostgreSQL packages and of a cluster made after it ----------

@pytest.mark.parametrize(("left", "made"), [("", True), ("\0" * 20, True), ("# mine\n", False), (None, False)])
def test_only_an_emptied_createcluster_conf_is_made_again(tmp_path, left, made):
    _put(tmp_path, "usr/share/postgresql-common/createcluster.conf", TEMPLATE)
    conf = tmp_path / "etc/postgresql-common/createcluster.conf"
    if left is not None:
        _put(tmp_path, "etc/postgresql-common/createcluster.conf", left)
    assert cluster.mend_createcluster_conf(root=tmp_path) is made
    if made:
        assert conf.read_text() == TEMPLATE
    elif left is not None:
        assert conf.read_text() == left


@POSIX
def test_a_package_with_an_emptied_file_is_installed_again(tmp_path, capsys):
    nothing, full = hashlib.md5(b"").hexdigest(), hashlib.md5(b"x").hexdigest()
    for pkg, name, text in (("postgresql-common", "usr/share/a", ""), ("libpq5:amd64", "usr/lib/b", "x")):
        _put(tmp_path, f"var/lib/dpkg/info/{pkg}.md5sums", f"{full}  {name}\n{nothing}  usr/share/shipped-empty\n")
        _put(tmp_path, name, text)
    _put(tmp_path, "usr/share/shipped-empty")
    assert cluster.emptied_packages(root=tmp_path) == ["postgresql-common"]
    rec = Recorder()
    apply_executor._relay_emptied_packages(apply_executor._Exec(rec, Path("."), tmp_path))
    assert rec.calls[-1][-4:] == ["--reinstall", "-y", "-q", "postgresql-common"], rec.calls
    assert "installing again: postgresql-common" in capsys.readouterr().out


def test_what_apt_put_down_is_written_out_before_the_next_step(tmp_path, monkeypatch):
    for prefix in PREFIXES:
        monkeypatch.delenv(prefix + "NO_SYSTEMD", raising=False)
    order: list = []
    monkeypatch.setattr(safe_fs, "flush_filesystems", lambda folders: order.append(list(folders)))
    apply.execute([Action("apt", "postgresql-common"), Action("daemon_reload")], run=order.append,
                  resources=tmp_path, root=tmp_path)
    assert order[0][-1] == "postgresql-common" and tmp_path / "usr" in order[1], order
    assert order[2] == ["systemctl", "daemon-reload"], order


def _made_cluster(root: Path, conf: str, databases: tuple[str, ...]) -> tuple[ClusterInfo, Path]:
    info = ClusterInfo(major=18, name=cluster.CLUSTER_NAME, socket_dir=cluster.SOCKET_DIR, port=5432,
                       data_dir=Path("/var/lib/postgresql/18/spoolwarden"), running=True, installed_by_kit=True)
    for number in databases:
        (root / "var/lib/postgresql/18/spoolwarden/base" / number).mkdir(parents=True)
    return info, _put(root, f"etc/postgresql/18/{cluster.CLUSTER_NAME}/postgresql.conf", conf)


@pytest.mark.parametrize(("conf", "databases", "added"), [
    ("port = 5432\n#include_dir = '...'\n", ("1", "4", "5"), True),
    ("port = 5432\n", ("1", "4", "5", "16384"), False),          # it holds a database
    ("port = 5432\n", (), False),                                # nothing to judge by
    ("include_dir = 'conf.d'\n", ("1", "4", "5"), False),
])
def test_only_an_empty_cluster_without_conf_d_is_made_to_read_it(tmp_path, monkeypatch, conf, databases, added):
    if os.name != "nt":    # the test's folders belong to the test's user, not to postgres
        monkeypatch.setattr(safe_fs, "supported", lambda: False)
    info, path = _made_cluster(tmp_path, conf, databases)
    assert cluster._include_conf_d(info, root=tmp_path) is added
    assert path.read_text() == conf + ("include_dir = 'conf.d'\n" if added else "")


# ---------- 3: an older database is brought up without a question ----------

def test_finishing_an_older_database_asks_nothing(monkeypatch):
    for prefix in PREFIXES:
        monkeypatch.delenv(prefix + "UPDATE", raising=False)
    monkeypatch.setattr(demo, "stop", lambda: None)
    monkeypatch.setattr(updates, "_require_root", lambda: True)
    monkeypatch.setattr(updates, "cut_short", lambda: False)    # a restored older database records no cut update
    monkeypatch.setattr(datastore_mode, "restore_held_text", lambda: "")
    asked: list[bool] = []
    assert updates.finish(lambda: asked.append(apply_executor._updating()) or 0) == 0
    assert asked == [True]
    assert not apply_executor._updating()


# ---------- 4: half-written setup files ----------

@pytest.mark.parametrize("comes_by", ["a write", "a setup"])
def test_a_half_written_lockout_file_left_by_a_power_cut_is_removed(tmp_path, monkeypatch, comes_by):
    for prefix in PREFIXES:
        monkeypatch.setenv(prefix + "ETC", str(tmp_path))
    assert config.paths().etc == tmp_path
    left = _put(tmp_path, "setup_lockout.xml.812.0a1b2c3d.tmp", "half")
    fresh = _put(tmp_path, "setup_lockout.xml.813.0a1b2c3d.tmp", "at work")
    os.utime(left, (time.time() - 600,) * 2)
    if comes_by == "a write":
        setup_code.Lockout(setup_code.lockout_file()).attempt("10.0.0.2")
    else:
        setup_code.ensure()
    assert not left.exists() and fresh.exists()
