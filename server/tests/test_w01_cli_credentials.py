"""A command run as the service user in ENTERPRISE_PG gets the keys the Hub's unit gets, and no other (D752).

The list is read from the unit's own text. The delivery runs for real in a user namespace with its own id range, where
the tests are root over a private mount table and can drop to another account.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from spoolwarden import cli, cli_credentials, database_ask, datastore_mode, hostlayout
from spoolwarden.apply import systemd_units
from spoolwarden.cli import event_handover
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store import conninfo, remote
from spoolwarden.enterprise.store.errors import StoreUnavailable
from test_cli_wrapper_routing import BASH, _route

ROOT = Path(__file__).resolve().parents[2]      # the repository
SERVER = ROOT / "server"                        # the folder that holds the spoolwarden package
HUB = hostlayout.HUB_UNIT                       # the unit whose keys a command is given
posix = pytest.mark.skipif(os.name == "nt", reason="the Hub's units and wrapper are Linux only")    # Linux-only tests
# a user namespace with a range of ids and a mount table of its own: root inside, nobody new outside
NAMESPACE = ["unshare", "--user", "--map-root-user", "--map-auto", "--mount"]


def _namespaces() -> bool:
    if os.name == "nt" or not shutil.which("unshare") or not shutil.which("setpriv"):
        return False
    return subprocess.run([*NAMESPACE, "setpriv", "--reuid=1", "--regid=1", "--clear-groups", "true"],
                          capture_output=True, timeout=30).returncode == 0


# marks the tests that deliver keys for real
namespaced = pytest.mark.skipif(not _namespaces(), reason="this machine gives no user namespace with a range of ids")


def _remote(auth):
    server = {"mode": "remote", "host": "db.example.com", "hostaddr": "192.0.2.10", "sslmode": "verify-full",
              "sslrootcert": f"{remote.DEFAULT_CRED_DIR}/root.crt", "auth": auth,
              "credentials_dir": remote.DEFAULT_CRED_DIR}
    return remote.render_remote_dropins(server)


def _hub_unit(auth):
    """The Hub's unit as apply writes it for a remote server with `auth`, with the master key as a credential."""
    dropins = {p.parent.name: t for p, t in _remote(auth).items()}
    return "\n".join([(ROOT / "install" / "systemd" / HUB).read_text(encoding="utf-8"),
                      systemd_units.enterprise_key_dropin_text(),
                      systemd_units.enterprise_db_dropin_text(HUB), dropins[f"{HUB}.d"]])


@posix
@pytest.mark.parametrize("auth,files", [
    ("cert", {"db_r.crt", "db_r.key", "db_w.crt", "db_w.key"}), ("scram-sha-256", {"db_r.pass", "db_w.pass"})])
def test_every_credential_of_the_hubs_unit_is_read_from_it(auth, files):
    text = _hub_unit(auth)
    loads, defaults, unknown = cli_credentials.parse_unit(text)
    assert set(loads) == files | {secrets_store.CREDENTIAL_NAME} and not defaults and not unknown
    assert set(loads) == set(re.findall(r"^\w*Credential\w*=([^:\s]+):", text, re.M))
    assert loads[secrets_store.CREDENTIAL_NAME] == (str(secrets_store.credential_path()), True)
    assert not any(encrypted for name, (_path, encrypted) in loads.items() if name in files)


def test_no_unit_is_given_a_credential_in_a_way_the_command_line_does_not_read():
    written = set()
    for path in [*(SERVER / "spoolwarden").rglob("*.py"), *(ROOT / "install" / "systemd").iterdir()]:
        if path.is_file() and path.name != "cli_credentials.py":
            written |= set(re.findall(r"(?:^|[\"'])(\w*Credential\w*)=(?=[{%\w/-])",
                                      path.read_text(encoding="utf-8"), re.M))
    assert written == {"LoadCredential", "LoadCredentialEncrypted", "SetCredential"}


def test_later_lines_win_and_an_empty_one_clears():
    loads, defaults, _unknown = cli_credentials.parse_unit(
        "# /etc/x\n[Service]\nLoadCredential=a:/one\nLoadCredential=\nLoadCredential=b:/two\n"
        "LoadCredentialEncrypted=b:/three\nSetCredential=b:gone\nEnvironment=X=Credential\n")
    assert loads == {"b": ("/three", True)} and defaults == {"b": "gone"}


@pytest.mark.parametrize("line", ["ImportCredential=db.*", "SetCredentialEncrypted=a:abc", "LoadCredential=a",
                                  "LoadCredential=../a:/x"])
def test_a_credential_line_that_is_not_understood_names_its_drop_in(line):
    dropin = f"/etc/systemd/system/{HUB}.d/50-own.conf"    # the file the line is in
    loads, _defaults, unknown = cli_credentials.parse_unit(
        f"# {dropin}\n[Service]\n{line}\nLoadCredential=b:/two\n")
    assert loads == {"b": ("/two", False)} and len(unknown) == 1
    assert dropin in unknown[0].what and line.split(":")[0] in unknown[0].what
    assert dropin in unknown[0].fix and "daemon-reload" in unknown[0].fix


@posix
def test_the_files_the_unit_names_are_read_and_a_default_stands_in_for_a_gone_one(tmp_path):
    (tmp_path / "a").write_bytes(b"\x00one")
    text = f"LoadCredential=a:{tmp_path / 'a'}\nLoadCredential=b:{tmp_path / 'none'}\nSetCredential=b:dflt\n"
    assert cli_credentials.read_credentials(text) == ({"a": b"\x00one", "b": b"dflt"}, [])


@posix
@pytest.mark.parametrize("name,fix", [("db_r.key", "put a good copy of the file back"),
                                      ("enterprise_master_key", "sudo spoolwarden enterprise key-import FILE")])
def test_a_key_that_is_gone_or_cannot_be_read_names_the_file_and_one_fix(tmp_path, name, fix):
    for path, said in ((tmp_path / "none", "is not there"), (tmp_path, "cannot be read")):
        files, (refused,) = cli_credentials.read_credentials(f"LoadCredential={name}:{path}\n")
        assert not files and said in refused.what and str(path) in refused.what
        assert refused.fix.startswith(fix)


@posix
def test_an_encrypted_key_is_decrypted_by_systemd_and_a_failure_is_a_sentence(tmp_path, monkeypatch):
    (tmp_path / "cred").write_bytes(b"sealed")
    tool = tmp_path / "systemd-creds"
    tool.write_text('#!/bin/sh\ncase "$2" in --name=k) printf "%s:" "$1"; cat "$3" ;; '
                    '*) echo "Failed to decrypt" >&2; exit 1 ;; esac\n', encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    assert cli_credentials.read_credentials(f"LoadCredentialEncrypted=k:{tmp_path / 'cred'}\n") == (
        {"k": b"decrypt:sealed"}, [])
    _files, (refused,) = cli_credentials.read_credentials(f"LoadCredentialEncrypted=other:{tmp_path / 'cred'}\n")
    assert "does not decrypt" in refused.what and "Failed to decrypt" in refused.what


@posix
def test_a_missing_file_is_two_plain_lines_and_the_command_still_runs(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli_credentials, "unit_text", lambda: f"LoadCredential=db_r.key:{tmp_path / 'none'}\n")
    ran = []    # the commands handed to exec
    monkeypatch.setattr(os, "execvpe", lambda *a: ran.append(a[1]))
    cli_credentials.main(["daemon", "--", "true", "--json"])
    got = capsys.readouterr()
    assert ran == [["true", "--json"]] and got.out == ""
    assert got.err.startswith("Warning: a key the Hub is given is not there: ") and got.err.count("\n") == 2


@posix
def test_a_refusal_is_two_plain_lines_and_the_command_is_not_run(monkeypatch, capsys):
    def unreadable():
        raise cli_credentials.Refused("the unit cannot be read", "sudo spoolwarden modules apply")
    monkeypatch.setattr(cli_credentials, "unit_text", unreadable)
    monkeypatch.setattr(os, "execvpe", lambda *a: pytest.fail("the command ran"))
    assert cli_credentials.main(["daemon", "--", "true", "--json"]) == 1
    got = capsys.readouterr()
    assert got.err.startswith("Error: the unit cannot be read.") and got.err.count("\n") == 2
    assert json.loads(got.out)["ok"] is False


@posix
@pytest.mark.parametrize("systemctl", [None, "#!/bin/sh\nexit 1\n"], ids=["not there", "fails"])
def test_a_unit_that_cannot_be_read_is_a_sentence(tmp_path, monkeypatch, capsys, systemctl):
    if systemctl:
        (tmp_path / "systemctl").write_text(systemctl, encoding="utf-8")
        (tmp_path / "systemctl").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(os, "execvpe", lambda *a: pytest.fail("the command ran"))
    assert cli_credentials.main(["daemon", "--", "true"]) == 1
    assert f"the Hub's unit {HUB} cannot be read" in capsys.readouterr().err


@pytest.fixture
def box():
    """A folder every account may walk into (pytest's own is the runner's alone), removed afterwards."""
    # not in TMPDIR: a run's own temp folder is the runner's alone as well
    folder = Path(tempfile.mkdtemp(prefix="sw-clicred-", dir="/tmp"))
    folder.chmod(0o755)
    (folder / "source").write_bytes(b"the-key")
    (folder / "source").chmod(0o600)
    yield folder
    shutil.rmtree(folder)


def _helper(box, command, unit=None):
    """The helper in the test namespace, its unit and mount point in `box`, running `command` as `daemon` (uid 1)."""
    unit = f"LoadCredential=db_w.key:{box / 'source'}\n" if unit is None else unit
    code = (f"import sys; sys.path.insert(0, {str(SERVER)!r})\nfrom pathlib import Path\n"
            "from spoolwarden import cli_credentials as c\n"
            f"c.RUN_DIR = Path({str(box / 'run')!r}); c.unit_text = lambda: {unit!r}\n"
            "raise SystemExit(c.main(sys.argv[1:]))\n")
    # systemd shares a real system's mounts, so the test's are shared too; then what the caller's own namespace sees
    after = f'mount --make-rshared / || exit; "$@"; r=$?; ls -A {box / "run"} 2>/dev/null; exit $r'
    return [*NAMESPACE, "sh", "-c", after, "sh", sys.executable, "-c", code, "daemon", "--",
            "setpriv", "--reuid=1", "--regid=1", "--clear-groups", "sh", "-c", command]


@namespaced
def test_the_command_reads_its_keys_and_nothing_else_of_it_changes(box):
    r = subprocess.run(_helper(box, 'cd "$CREDENTIALS_DIRECTORY" && ls && cat db_w.key && echo && '
                                    'stat -c "%a %u %g" . db_w.key && stat -f -c %T . && echo "$MARK" && cat && exit 7'),
                       capture_output=True, text=True, timeout=60, input="typed\n", env={**os.environ, "MARK": "kept"})
    assert r.stdout == "db_w.key\nthe-key\n500 1 1\n400 1 1\nramfs\nkept\ntyped\n", r.stderr
    assert r.returncode == 7
    assert list((box / "run").iterdir()) == []


@namespaced
def test_no_key_is_seen_outside_and_a_killed_command_leaves_none(box):
    proc = subprocess.Popen(_helper(box, 'cat "$CREDENTIALS_DIRECTORY/db_w.key"; echo; exec sleep 60'),
                            stdout=subprocess.PIPE, text=True, start_new_session=True)
    try:
        assert proc.stdout.readline() == "the-key\n"
        assert list((box / "run").iterdir()) == []          # its namespace alone sees the files
        assert str(box / "run") not in Path("/proc/self/mountinfo").read_text()
        os.killpg(proc.pid, signal.SIGKILL)
        assert proc.wait(timeout=30) == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.stdout.close()
    assert list((box / "run").iterdir()) == []


@namespaced
def test_two_commands_at_once_each_have_their_own_keys(box):
    wait = f'cat "$CREDENTIALS_DIRECTORY"/*; echo; sleep 2; cat "$CREDENTIALS_DIRECTORY"/*'
    (box / "other").write_bytes(b"the-other")
    first = subprocess.Popen(_helper(box, wait), stdout=subprocess.PIPE, text=True)
    time.sleep(0.5)
    second = subprocess.Popen(_helper(box, wait, f"LoadCredential=db_w.key:{box / 'other'}\n"),
                              stdout=subprocess.PIPE, text=True)
    assert first.communicate(timeout=60)[0] == "the-key\nthe-key"
    assert second.communicate(timeout=60)[0] == "the-other\nthe-other"


@namespaced
def test_a_unit_with_no_credential_mounts_nothing(box):
    r = subprocess.run(_helper(box, 'echo "keys=[$CREDENTIALS_DIRECTORY]"', unit="[Service]\n"), capture_output=True,
                       text=True, timeout=60, env={**os.environ, "CREDENTIALS_DIRECTORY": "/callers/own"})
    assert r.stdout == "keys=[]\n" and not (box / "run").exists(), r.stderr


def _record(mode):
    return datastore_mode.render(datastore_mode.Record(mode=mode))


@posix
@pytest.mark.skipif(BASH is None, reason="the wrapper is a bash script")
@pytest.mark.parametrize("args", [["printer", "list"], ["--plain", "pair"], ["status"]], ids=" ".join)
@pytest.mark.parametrize("mode", [datastore_mode.ENTERPRISE_PG, datastore_mode.LEGACY_SPLIT])
def test_with_the_database_on_the_wrapper_starts_the_command_through_the_key_helper(tmp_path, args, mode):
    got = _route(tmp_path, args, record=_record(mode))
    user = hostlayout.HUB_USER
    assert got.startswith(f"KEYS -I -m spoolwarden.cli_credentials {user} -- runuser -u {user} -- ")
    assert got.endswith(" ".join(args))


@posix
@pytest.mark.skipif(BASH is None, reason="the wrapper is a bash script")
@pytest.mark.parametrize("mode", [datastore_mode.HOME, None])
def test_in_every_other_mode_the_wrapper_runs_the_command_as_before(tmp_path, mode):
    got = _route(tmp_path, ["printer", "list"], record=None if mode is None else _record(mode))
    assert got.startswith("AS-USER ")


@posix
@pytest.mark.skipif(BASH is None, reason="the wrapper is a bash script")
def test_a_root_command_never_goes_through_the_key_helper(tmp_path):
    assert _route(tmp_path, ["config", "show"], record=_record(datastore_mode.ENTERPRISE_PG)) == "AS-ROOT config show"


@posix
@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="root can read every folder")
def test_a_database_file_in_roots_folder_without_a_credential_is_named(tmp_path, monkeypatch):
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    closed = tmp_path / "db"
    closed.mkdir(mode=0o000)
    cfg = conninfo.DatabaseConfig(mode="remote", dbname="d", port=5432, roles={}, credentials_dir=str(closed))
    try:
        with pytest.raises(StoreUnavailable) as refused:
            conninfo._resolve_credential_file(cfg, "service_r", "crt")
    finally:
        closed.chmod(0o700)
    assert refused.value.reason == "credential_unreadable" and "service_r.crt" in str(refused.value)
    what, fix = database_ask.say_unread(refused.value.reason)
    assert "certificate or password file" in what and "sudo spoolwarden modules apply" in fix
    assert conninfo._resolve_credential_file(cfg, "service_r", "crt") == str(closed / "service_r.crt")


def test_a_missing_key_ends_a_command_in_a_sentence(monkeypatch, capsys):
    def gone(*_a, **_k):
        raise secrets_store.SecretsError("Enterprise master key not found")
    monkeypatch.setattr(cli, "_main", gone)
    assert cli.main(["printer", "list"]) == 1
    err = capsys.readouterr().err
    assert "Enterprise master key not found." in err and "sudo spoolwarden modules apply" in err
    assert "Traceback" not in err


def test_an_event_not_handed_over_for_want_of_a_key_does_not_say_the_hub_is_down(capsys):
    def gone():
        raise secrets_store.SecretsError("Enterprise master key not found")
    sink = event_handover.HandoverSink()
    sink.write(sorted(event_handover.event_kinds.CLI_HANDOVER_KINDS)[0], "hub")
    event_handover.finish(sink, gone)
    err = capsys.readouterr().err
    assert "could not read the Hub's key (Enterprise master key not found)" in err and "is not running or" not in err
