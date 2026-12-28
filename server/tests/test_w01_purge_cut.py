"""D796: a full removal has no way round its check and no dead end. The whole of `uninstall.sh` runs on a stand-in Hub
(every system path below a short folder of its own) with a real PostgreSQL cluster, and is cut in front of every step it
marks (`# STEP name`): the purge run again finishes, and `install.sh` either says how to finish or finds a whole Hub.
Nothing of the machine is touched: the commands that would are stand-ins on PATH."""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest
import sw_leftovers

from test_uninstall_pg_leftovers import default_signals

SCRIPT = Path(__file__).resolve().parents[2] / "install" / "uninstall.sh"       # the script under test
INSTALLER = SCRIPT.with_name("install.sh")                                      # what is run after it
TEXT = SCRIPT.read_text(encoding="utf-8")                                       # its text, for the list of steps
STEPS = re.findall(r"(?m)^ *# STEP (\S+)$", TEXT)                              # the list the script itself keeps
UNITS = ["filament-kit-web.service", "filament-kit-backup.timer", "filament-kit-setup-job@.service",
         "filament-kit.service"]                                                # what `modules units` answers
RUNNING = ["filament-kit-web.service", "filament-kit-backup.timer", "filament-kit-setup-job@7.service",
           "filament-kit.service"]                                              # what runs when the purge starts


def _pg_bin() -> Path | None:
    found = sorted(Path("/usr/lib/postgresql").glob("[0-9]*/bin/pg_ctl"), key=lambda p: int(p.parts[-3]))
    return found[-1].parent if found else None


PG_BIN = _pg_bin()                      # the server programs, or None where there is no PostgreSQL
MAJOR = PG_BIN.parent.name if PG_BIN else "16"      # the version of the real cluster
OTHER = "11"                            # the version of the second, imitated cluster: no programs of it are there

pytestmark = pytest.mark.skipif(    # these run a shell script and a real server
    os.name != "posix" or PG_BIN is None or os.geteuid() == 0,
                                reason="a shell script, Linux paths and a PostgreSQL to start as an ordinary user")


def _rooted(text: str, root: Path) -> str:
    """`text` with every system folder it names moved below `root`."""
    return re.sub(r"(?<![A-Za-z0-9_.}])/(etc|var|opt|run|usr/local/bin)\b", lambda m: f"{root}/{m[1]}", text)


def _cut_points(text: str) -> str:
    """Every step marker becomes the place where `CUT` ends the run, as a power cut would."""
    return re.sub(r"(?m)^( *)# STEP (\S+)$", lambda m: f'{m[1]}[ "${{CUT:-}}" != {m[2]} ] || kill -9 $$', text)


# stand-in for systemctl: states in files, the cluster's unit starts the real server
SYSTEMCTL = r"""#!/bin/bash
for u; do :; done
pg() {              # pg start|stop UNIT: the real cluster of that unit
    local v=${2#postgresql@}; v=${v%-spoolwarden.service}
    [ -x "@BIN@/pg_ctl" ] && [ "$v" = "@MAJOR@" ] || return 1
    if [ "$1" = start ]; then
        "@BIN@/pg_ctl" -D "@ROOT@/etc/postgresql/$v/spoolwarden" status >/dev/null 2>&1 && return 0
        "@BIN@/pg_ctl" -D "@ROOT@/etc/postgresql/$v/spoolwarden" -w -l "$STUBS/pg.log" start >/dev/null 2>&1
    else
        "@BIN@/pg_ctl" -D "@ROOT@/etc/postgresql/$v/spoolwarden" -m fast -w stop >/dev/null 2>&1 || true
    fi
}
off() { grep -vxF -- "$1" "$STUBS/active" > "$STUBS/left"; mv -f "$STUBS/left" "$STUBS/active"; }
masked() { [ -L "@ROOT@/run/systemd/system.control/$1" ]; }
echo "$*" >> "$STUBS/systemctl"
case "$1" in
    is-active) grep -qxF -- "$u" "$STUBS/active" ;;
    show) if grep -qxF -- "$u" "$STUBS/active"; then echo active; else echo inactive; fi ;;
    list-units) grep -E "^${u%\*.service}.+\.service$" "$STUBS/active" | sed 's/$/ loaded active running x/' ;;
    start | enable)
        [ "$1 $2" != "enable --now" ] && [ "$1" != start ] && exit 0
        masked "$u" && exit 1
        case "$u" in postgresql@*) pg start "$u" || exit 1 ;; esac
        off "$u"; echo "$u" >> "$STUBS/active" ;;
    stop | disable)
        [ "$1" != disable ] || [ "$2" = --now ] || exit 0
        [ ! -e "$STUBS/hangup" ] || [ "$u" != "$(cat "$STUBS/hangup")" ] || { rm "$STUBS/hangup"; kill -HUP "$PPID"; }
        grep -qxF -- "$u" "$STUBS/stuck" 2>/dev/null && exit 1
        case "$u" in postgresql@*) pg stop "$u" ;; esac
        off "$u" ;;
esac
exit 0
"""
# stand-in for pg_conftool over the sandbox's settings
CONFTOOL = r"""#!/bin/bash
[ "$1" = -s ] || exit 2
sed -n "s/^$5 *= *'\{0,1\}\([^']*\)'\{0,1\}$/\1/p" "@ROOT@/etc/postgresql/$2/$3/postgresql.conf" 2>/dev/null
"""
# stand-in for pg_dropcluster: stops the real server, removes data and settings
DROP = r"""#!/bin/bash
conf="@ROOT@/etc/postgresql/$2/$3"
data=$(pg_conftool -s "$2" "$3" show data_directory)
echo "drop $2/$3" >> "$STUBS/dropped"
grep -qxF -- "$2" "$STUBS/nodrop" 2>/dev/null && exit 1
[ "$2" != "@MAJOR@" ] || "@BIN@/pg_ctl" -D "$conf" -m immediate -w stop >/dev/null 2>&1
[ ! -d "$data" ] || rm -rf "$data"
rm -f "$conf/postgresql.conf" "$conf/pg_hba.conf" "$conf/pg_ident.conf"
rmdir "$conf"/* "$conf" "@ROOT@/etc/postgresql/$2" 2>/dev/null
exit 0
"""
# stand-in for the installed check: notes what the cluster looks like while it runs
PROGRAM = r"""#!/bin/bash
[ "$2" != -c ] || exit 0
printf '%s\n' "$@" > "$STUBS/asked"
case "$*" in *--preview*) exit 0 ;; esac
echo decide >> "$STUBS/systemctl"
while [ $# -gt 0 ]; do
    if [ "$1" = --pg-folder ]; then
        {
            stat -c 'mode %a' "$2"
            "@BIN@/psql" -X -qtA -h "$2" -p @PORT@ -U postgres -d postgres -c "SELECT 'listen [' || current_setting('listen_addresses') || ']'"
            "@BIN@/psql" -X -qtA -h "@ROOT@/run/spoolwarden-db" -p @PORT@ -U postgres -d postgres -c 'SELECT 1' >/dev/null 2>&1 \
                && echo ordinary-socket-open || echo ordinary-socket-closed
            ls "@ROOT@/run/systemd/system.control"
        } > "$STUBS/seen"
    fi
    shift
done
[ ! -e "$STUBS/refuse" ]
"""
PLAIN = {       # stand-ins for what needs root or would reach the machine
    "runuser": '#!/bin/sh\nshift 3\nexec "$@"\n',
    "id": '#!/bin/sh\n[ "$1" = -u ] && [ $# -eq 1 ] && { echo 0; exit 0; }\nexit 1\n',
    "chown": "#!/bin/sh\nexit 0\n", "chgrp": "#!/bin/sh\nexit 0\n", "userdel": "#!/bin/sh\nexit 0\n",
    "groupdel": "#!/bin/sh\nexit 0\n", "getent": "#!/bin/sh\nexit 2\n", "udevadm": "#!/bin/sh\nexit 0\n",
    "nginx": "#!/bin/sh\nexit 0\n", "apt-get": '#!/bin/sh\necho "$*" >> "$STUBS/apt"\n',
    "dpkg-query": "#!/bin/sh\necho not-installed\n",
}


@pytest.fixture(scope="module")
def template():
    """A cluster's data folder, made once and copied for every Hub."""
    top = sw_leftovers.own(tempfile.mkdtemp(prefix="swt-", dir="/tmp"))
    try:
        subprocess.run([str(PG_BIN / "initdb"), "-D", str(top / "data"), "-U", "postgres", "-A", "trust", "-N",
                        "--no-locale", "-E", "UTF8"], check=True, capture_output=True, timeout=120)
        yield top / "data"
    finally:
        shutil.rmtree(top, ignore_errors=True)


RUN_FOLDERS = ("run/spoolwarden-listener", "run/spoolwarden-inventory", "run/spoolwarden-cli")   # left by services


class Hub:
    """One stand-in Hub below `root`: `local`, `remote` or `two` clusters."""

    def __init__(self, root: Path, kind: str, template: Path):
        self.root, self.kind, self.stubs = root, kind, root / "stubs"
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        for name in ("stubs", "bin", "rel", "kept", "etc/spoolwarden-authority", "etc/filament-kit/enterprise",
                     "etc/systemd/system", "opt/filament-kit/venv/bin", "var/lib/filament-kit", "run/spoolwarden-db",
                     "usr/local/bin", *RUN_FOLDERS):
            (root / name).mkdir(parents=True, exist_ok=True)
        (root / "run/spoolwarden-listener/bridge.secret").write_text("x\n")
        stubs = {**PLAIN, "systemctl": SYSTEMCTL, "pg_conftool": CONFTOOL, "pg_dropcluster": DROP}
        for name, text in stubs.items():
            self._program(root / "bin" / name, text)
        self._program(root / "opt/filament-kit/venv/bin/python", PROGRAM)
        self._program(root / "opt/filament-kit/venv/bin/filament-kit", "#!/bin/sh\nprintf '%s\\n' " + " ".join(UNITS))
        (root / "etc/spoolwarden-authority/datastore-mode.xml").write_text("x\n")
        mode = "remote" if kind == "remote" else "local"
        (self.stubs / "active").write_text("".join(f"{u}\n" for u in RUNNING))
        self.database = root / "etc/filament-kit/enterprise/database.xml"
        self.database.write_text(f'<database mode="{mode}">\n  <server port="{self.port}" />\n</database>\n')
        (root / "kept/proof").write_text("x\n")
        self.args = ["--purge", "--backup", str(root / "kept/proof")]
        if kind != "remote":
            self.conf, self.data = self._cluster(MAJOR)
            shutil.copytree(template, self.data, dirs_exist_ok=True)
            os.chmod(self.data, 0o700)
        if kind == "two":
            self.other_conf, self.other = self._cluster(OTHER)
            (self.other / "global").mkdir()
            (self.other / "global/pg_control").write_bytes(b"AAAAAAAA")
            (self.other / "PG_VERSION").write_text(f"{OTHER}\n")
            self.args += ["--discard-database", f"{OTHER}/spoolwarden"]
        (root / "rel/uninstall.sh").write_text(_cut_points(_rooted(TEXT, root)))
        self.env = {**os.environ, "PATH": f"{root}/bin:{PG_BIN}:{os.environ['PATH']}", "STUBS": str(self.stubs),
                    "PG_BIN": str(PG_BIN.parents[1]), "PGUSER": "postgres", "PGCONNECT_TIMEOUT": "10"}
        if kind != "remote":
            subprocess.run([str(root / "bin/systemctl"), "start", f"postgresql@{MAJOR}-spoolwarden.service"],
                           env=self.env, check=True, timeout=60)
            (self.stubs / "systemctl").unlink()

    def _program(self, path: Path, text: str) -> None:
        for old, new in (("@ROOT@", str(self.root)), ("@BIN@", str(PG_BIN)), ("@MAJOR@", MAJOR),
                         ("@PORT@", str(self.port))):
            text = text.replace(old, new)
        path.write_text(text)
        path.chmod(0o755)

    def _cluster(self, version: str) -> tuple[Path, Path]:
        conf = self.root / f"etc/postgresql/{version}/spoolwarden"
        data = self.root / f"var/lib/postgresql/{version}/spoolwarden"
        conf.mkdir(parents=True)
        data.mkdir(parents=True)
        (conf / "postgresql.conf").write_text(
            f"data_directory = '{data}'\nhba_file = '{conf}/pg_hba.conf'\nident_file = '{conf}/pg_ident.conf'\n"
            f"port = '{self.port}'\nlisten_addresses = '127.0.0.1'\n"
            f"unix_socket_directories = '{self.root}/run/spoolwarden-db'\nfsync = 'off'\n")
        (conf / "pg_hba.conf").write_text("local all all trust\n")
        (conf / "pg_ident.conf").write_text("")
        (conf / ".fk-installed").write_text(f"cluster=spoolwarden\ninstalled_packages=postgresql-{version}\n")
        return conf, data

    def purge(self, *more: str, cut: str = "", script: Path | None = None, status: int | None = None):
        done = subprocess.run(["bash", str(script or self.root / "rel/uninstall.sh"), *self.args, *more],
                              env={**self.env, "CUT": cut}, input="purge\n", capture_output=True, text=True,
                              timeout=180, preexec_fn=default_signals)    # a run under nohup ignores SIGHUP
        if status is not None:
            assert done.returncode == status, done.stdout + done.stderr
        return done

    def install(self) -> subprocess.CompletedProcess:
        """install.sh's own part for a purge that did not finish."""
        text = INSTALLER.read_text(encoding="utf-8")
        part = text[text.index("# BEGIN unfinished purge"):text.index("# END unfinished purge")]
        script = f'die() {{ printf "%s\\n" "$*" >&2; exit 1; }}; HERE={self.root}/rel\n' + _rooted(part, self.root)
        return subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=self.env, capture_output=True, text=True,
                              timeout=90)

    def running(self) -> set[str]:
        return set((self.stubs / "active").read_text().split())

    def held(self) -> list[str]:
        control = self.root / "run/systemd/system.control"
        return sorted(p.name for p in control.iterdir()) if control.is_dir() else []

    def serves(self) -> bool:
        """The cluster starts as usual, on its ordinary socket."""
        subprocess.run([str(self.root / "bin/systemctl"), "start", f"postgresql@{MAJOR}-spoolwarden.service"],
                       env=self.env, check=True, timeout=60)
        done = subprocess.run([str(PG_BIN / "psql"), "-X", "-qtA", "-h", str(self.root / "run/spoolwarden-db"), "-p",
                               str(self.port), "-d", "postgres", "-c", "SHOW listen_addresses"], env=self.env,
                              capture_output=True, text=True, timeout=30)
        return done.stdout.strip() == "127.0.0.1"

    def assert_purged(self) -> None:
        for gone in ("opt/filament-kit", "etc/filament-kit", "etc/spoolwarden-authority", "var/lib/filament-kit",
                     "etc/spoolwarden-export-trust/database-removed",
                     "etc/spoolwarden-export-trust/finish-purge.sh", *RUN_FOLDERS):
            assert not (self.root / gone).exists(), gone
        assert not list((self.root / "var/lib/postgresql").glob("*/spoolwarden/PG_VERSION"))
        assert not self.held()

    def assert_whole(self) -> None:
        assert (self.root / "opt/filament-kit/venv/bin/python").exists() and self.database.exists()
        assert (self.root / "etc/spoolwarden-authority/datastore-mode.xml").exists() and not self.held()
        if self.kind != "remote":
            assert (self.data / "PG_VERSION").exists() and self.serves()

    def close(self) -> None:
        for conf in self.root.glob("etc/postgresql/*/spoolwarden"):
            subprocess.run([str(PG_BIN / "pg_ctl"), "-D", str(conf), "-m", "immediate", "stop"], capture_output=True,
                           timeout=60)
        for pid in self.root.glob("var/lib/postgresql/*/spoolwarden/postmaster.pid"):
            try:
                os.kill(int(pid.read_text().split()[0]), 9)
            except (OSError, ValueError, IndexError):
                pass


@pytest.fixture
def make(template):
    """A Hub of the kind asked for, in a short folder (a socket's path has a limit); stopped and removed afterwards."""
    made: list[Hub] = []

    def build(kind: str = "local") -> Hub:
        hub = Hub(sw_leftovers.own(tempfile.mkdtemp(prefix="swp-", dir="/tmp")), kind, template)
        made.append(hub)
        return hub

    try:
        yield build
    finally:
        for hub in made:
            hub.close()
            shutil.rmtree(hub.root, ignore_errors=True)


KINDS = ("local", "remote", "two")      # the Hubs of the acceptance table


@pytest.mark.parametrize("kind", KINDS)
def test_a_purge_that_is_not_cut_ends_purged(make, kind):
    hub = make(kind)
    done = hub.purge(status=0)
    assert "removed, including all data" in done.stdout or kind == "two", done.stdout
    hub.assert_purged()


def _not_reached(kind: str) -> set[str]:
    """The steps a Hub of that kind does not come to."""
    return {"drop-noted", "cluster-drop", "drop-marked"} if kind == "remote" else set()


def test_the_script_keeps_the_list_of_its_steps():
    assert len(STEPS) == len(set(STEPS)) >= 25
    assert {"hold-begin", "stop", "private", "check", "mark", "cluster-drop", "program", "mark-removed"} <= set(STEPS)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("step", STEPS)
def test_cut_in_front_of_a_step_and_purged_again(make, step, kind):
    hub = make(kind)
    cut = hub.purge(cut=step)
    assert (cut.returncode == -9) is (step not in _not_reached(kind)), cut.stdout + cut.stderr
    if cut.returncode == -9:
        again = hub.purge(status=0)
        assert "No settings or database of it were found" not in again.stdout
    hub.assert_purged()


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("step", STEPS)
def test_cut_in_front_of_a_step_and_installed_over(make, step, kind):
    """`install.sh` changes nothing and names the command while a mark is there; else the Hub is whole."""
    hub = make(kind)
    cut = hub.purge(cut=step)
    if cut.returncode != -9:
        assert step in _not_reached(kind)
        return
    mark = hub.root / "etc/spoolwarden-export-trust/database-removed"
    marked = mark.exists()
    before = mark.read_text() if marked else ""
    done = hub.install()
    assert (done.returncode == 1) is marked, done.stderr
    if not marked:
        hub.assert_whole()
        return
    assert mark.read_text() == before and "did not finish on this machine; nothing was changed" in done.stderr
    finish = [x for x in before.splitlines() if x.startswith("finish with: sudo bash ")][-1]
    assert "finish-purge.sh --purge --backup" in finish and finish.removeprefix("finish with: ") in done.stderr
    hub.purge(script=hub.root / "etc/spoolwarden-export-trust/finish-purge.sh", status=0)
    hub.assert_purged()
    assert hub.install().returncode == 0


def test_every_unit_is_held_down_and_the_cluster_reached_by_nobody_else_while_the_check_runs(make):
    hub = make()
    (hub.stubs / "refuse").touch()
    conf = (hub.conf / "postgresql.conf").read_bytes()
    done = hub.purge(status=1)
    seen = (hub.stubs / "seen").read_text().split("\n")
    assert seen[:3] == ["mode 700", "listen []", "ordinary-socket-closed"], seen
    held = {x for x in seen[3:] if x}
    assert {*UNITS, "filament-kit-setup-job@7.service", f"postgresql@{MAJOR}-spoolwarden.service"} <= held
    assert "services were started again" in done.stderr
    assert hub.running() >= {*RUNNING, f"postgresql@{MAJOR}-spoolwarden.service"}
    assert (hub.conf / "postgresql.conf").read_bytes() == conf
    hub.assert_whole()
    assert not (hub.root / "etc/spoolwarden-export-trust/database-removed").exists()


@pytest.mark.parametrize("unit", ["filament-kit-web.service", "filament-kit-setup-job@7.service"])
def test_a_unit_that_does_not_stop_refuses_the_purge(make, unit):
    hub = make()
    (hub.stubs / "stuck").write_text(f"{unit}\n")
    done = hub.purge(status=1)
    assert f"Nothing was removed. {unit} did not stop (it is active)" in done.stderr
    assert "decide" not in (hub.stubs / "systemctl").read_text().split("\n")
    assert hub.running() >= set(RUNNING)
    hub.assert_whole()


def test_a_cluster_that_will_not_start_for_the_purge_alone_refuses(make):
    hub = make()
    hub.env["PG_BIN"] = str(hub.root / "no-programs")
    done = hub.purge(status=1)
    assert f"PostgreSQL cluster {MAJOR}/spoolwarden could not be started where only this purge reaches it" in done.stderr
    assert not (hub.stubs / "asked").read_text().count("--pg-folder")
    hub.assert_whole()


def test_a_session_that_got_in_is_put_out(make):
    hub = make()
    head = TEXT[TEXT.index("# BEGIN hold"):TEXT.index("# END hold")]
    start = f"""set -euo pipefail
PURGE_RUN_DIR={hub.root}/run/spoolwarden-purge; PG_BIN={PG_BIN.parents[1]}; PG_ETC={hub.root}/etc/postgresql
pg_show() {{ pg_conftool -s "$1" spoolwarden show "$2"; }}
systemctl stop postgresql@{MAJOR}-spoolwarden.service
hold_begin
pg_private {MAJOR}
psql -X -qtA -h "$PURGE_RUN_DIR/sock" -p {hub.port} -d postgres -c 'SELECT pg_sleep(60)' >/dev/null 2>&1 &
sleeper=$!
sleep 1
pg_shut_out {MAJOR}
if wait $sleeper; then echo STILL-IN; else echo PUT-OUT; fi
hold_release
"""
    done = subprocess.run(["bash", "-c", head + start], env=hub.env, capture_output=True, text=True, timeout=90)
    assert done.stdout.split() == ["PUT-OUT"], done.stdout + done.stderr
    assert not (hub.root / "run/spoolwarden-purge/release.sh").exists()


@pytest.mark.parametrize("kind,said", [("local", f"being removed: cluster {MAJOR}/spoolwarden ("),
                                       ("remote", "its remote database is left alone, checked at ")])
def test_the_mark_is_written_before_anything_goes(make, kind, said):
    hub = make(kind)
    hub.purge(cut="private-stop")
    assert said in (hub.root / "etc/spoolwarden-export-trust/database-removed").read_text()
    assert (hub.root / "opt/filament-kit").is_dir() and (kind == "remote" or (hub.data / "PG_VERSION").is_file())


def test_after_the_mark_a_database_that_is_still_there_is_checked_again(make):
    hub = make()
    hub.purge(cut="cluster-drop")
    (hub.stubs / "refuse").touch()
    hub.purge(status=1)
    assert (hub.data / "PG_VERSION").is_file() and (hub.root / "opt/filament-kit").is_dir()


def test_once_the_database_is_gone_no_check_program_and_no_proof_is_asked(make):
    hub = make()
    hub.purge(cut="drop-marked")
    (hub.root / "opt/filament-kit/venv/bin/python").write_text("#!/bin/sh\nexit 127\n")     # as without libpq
    hub.args = ["--purge"]
    done = hub.purge(status=0)
    assert "going on with it" in done.stdout and "services were started again" not in done.stdout + done.stderr
    hub.assert_purged()


def test_a_record_that_names_postgresql_does_not_stop_a_cut_purge_whose_program_is_half_gone(make):
    hub = make()
    hub.purge(cut="drop-marked")
    (hub.root / "etc/spoolwarden-authority/datastore-mode.xml").write_text("  <mode>ENTERPRISE_PG</mode>\n")
    (hub.root / "opt/filament-kit/venv/bin/python").write_text("#!/bin/sh\nexit 1\n")      # it cannot be imported
    hub.args = ["--purge"]
    hub.purge(status=0)
    hub.assert_purged()


def test_two_clusters_cut_after_the_first_keep_everything_while_the_second_s_disk_is_away(make):
    hub = make("two")
    cut = hub.purge(cut="packages")
    assert cut.returncode == -9
    hub = make("two")
    (hub.stubs / "nodrop").write_text(f"{OTHER}\n")
    hub.purge(cut="drop-marked")                    # the first cluster is gone and marked
    os.rename(hub.other, hub.root / "away")
    done = hub.purge(status=1)
    assert "Nothing else was removed" in done.stdout and "services were started again" not in done.stdout + done.stderr
    assert (hub.root / "opt/filament-kit").is_dir() and hub.database.exists()
    assert (hub.root / "etc/spoolwarden-authority/datastore-mode.xml").exists()
    os.rename(hub.root / "away", hub.other)
    (hub.stubs / "nodrop").unlink()
    hub.purge(status=0)
    hub.assert_purged()


def test_a_cluster_that_cannot_be_dropped_with_nothing_removed_leaves_no_mark(make):
    hub = make()
    (hub.stubs / "nodrop").write_text(f"{MAJOR}\n")
    done = hub.purge(status=1)
    assert "Nothing else was removed" in done.stdout
    assert not (hub.root / "etc/spoolwarden-export-trust/database-removed").exists()
    assert hub.install().returncode == 0
    hub.assert_whole()


def test_packages_stay_while_another_cluster_exists(make):
    hub = make()
    (hub.root / "etc/postgresql/15/main").mkdir(parents=True)
    (hub.root / "etc/postgresql/15/main/postgresql.conf").write_text(f"data_directory = '{hub.root}/main-data'\nport = '5999'\n")
    done = hub.purge(status=0)
    assert "Other PostgreSQL clusters are on this machine: 15/main" in done.stdout
    assert not (hub.stubs / "apt").exists()
    hub.assert_purged()


def test_a_hang_up_during_the_stops_starts_the_services_again(make):
    hub = make()
    (hub.stubs / "hangup").write_text("filament-kit-backup.timer")
    done = hub.purge()
    assert done.returncode != 0, done.stdout
    assert hub.running() >= set(RUNNING)
    hub.assert_whole()


def test_the_installer_keeps_this_release_s_removal_script_beside_the_program(tmp_path):
    text = INSTALLER.read_text(encoding="utf-8")
    block = text[text.index("# BEGIN removal script"):text.index("# END removal script")]
    subprocess.run(["bash", "-euc", f"HERE={SCRIPT.parent}; OPT={tmp_path}; release_name=1.2.3-py3\n" + block],
                   check=True, timeout=30)
    assert (tmp_path / "uninstall.sh").read_bytes() == SCRIPT.read_bytes()
    version, digest = (tmp_path / "uninstall.sh.sha256").read_text().split()
    assert version == "1.2.3" and len(digest) == 64
    assert text.index('rm -f "$FK_MARKER" "$OPT/uninstall.sh.sha256"') < text.index("\ninstall_program\n")


# stand-in for sync: per call, whether the mark is there and the kept script is whole, then the files asked for
SYNC = r"""#!/bin/bash
keep="@ROOT@/etc/spoolwarden-export-trust"
[ -e "$keep/database-removed" ] && mark=marked || mark=unmarked
cmp -s "$keep/finish-purge.sh" "@ROOT@/rel/uninstall.sh" && script=whole || script=partial
echo "$mark $script $*" >> "$STUBS/sync"
"""
# stand-in for cp that is cut half way through writing the kept script
HALF_CP = r"""#!/bin/bash
case "$3" in
    */finish-purge.sh*) head -c 200 "$2" > "$3"; kill -9 "$PPID"; exit 1 ;;
esac
exec /bin/cp "$@"
"""


def test_the_kept_script_is_on_disk_before_the_mark_is(make):
    hub = make("local")
    hub._program(hub.root / "bin/sync", SYNC)
    hub.purge(cut="private-stop")
    syncs = (hub.stubs / "sync").read_text().splitlines()
    first = next(i for i, line in enumerate(syncs) if "finish-purge.sh" in line)
    assert syncs[first].startswith("unmarked "), syncs
    named = next(i for i, line in enumerate(syncs) if line.startswith("unmarked whole ")
                 and line.endswith("/etc/spoolwarden-export-trust"))         # the folder, with the script's final name
    assert named < next(i for i, line in enumerate(syncs) if line.startswith("marked ")), syncs


def test_a_cut_while_the_script_is_kept_again_leaves_the_one_the_mark_names(make):
    hub = make("local")
    hub.purge(cut="private-stop")
    kept = hub.root / "etc/spoolwarden-export-trust/finish-purge.sh"
    before = kept.read_bytes()
    hub._program(hub.root / "bin/cp", HALF_CP)
    hub.purge()
    assert kept.read_bytes() == before


def _start_link(hub) -> Path:
    link = hub.root / f"etc/systemd/system/multi-user.target.wants/postgresql@{MAJOR}-spoolwarden.service"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(hub.root / "etc/systemd/system/postgresql@.service")
    return link


def test_no_start_link_of_the_removed_cluster_stays(make):
    hub = make("local")
    link = _start_link(hub)
    hub.purge(status=0)
    assert not link.is_symlink()


def test_the_cluster_s_unit_is_not_masked_when_the_drop_disables_it(make):
    """systemctl cannot disable a masked unit: it leaves the link and prints a page of advice."""
    hub = make("local")
    link = _start_link(hub)
    drop = hub.root / "bin/pg_dropcluster"
    unit = f"{hub.root}/run/systemd/system.control/postgresql@{MAJOR}-spoolwarden.service"
    disable = (f'if [ -L "{unit}" ]; then echo "The unit files have no installation config" >&2\n'
               f'else rm -f "{link}"; echo disabled >> "$STUBS/disabled"; fi\n')
    drop.write_text(drop.read_text().replace("#!/bin/bash\n", "#!/bin/bash\n" + disable))
    done = hub.purge(status=0)
    assert "no installation config" not in done.stderr, done.stderr
    assert (hub.stubs / "disabled").exists()
    hub.assert_purged()


# the packages of this machine, as dpkg-query -W answers for 'postgresql*'
PACKAGES = r"""#!/bin/sh
case "$*" in
    *'postgresql*'*) printf 'install ok installed|postgresql-16\ninstall ok installed|postgresql-client-16\n'
                     printf 'install ok installed|postgresql-common\ndeinstall ok config-files|postgresql-14\n' ;;
    *) echo not-installed ;;
esac
"""


def test_a_remote_hub_s_removal_names_the_postgresql_packages_that_stay(make):
    hub = make("remote")
    hub._program(hub.root / "bin/dpkg-query", PACKAGES)
    hub.env.update(SPOOLWARDEN_ETC=str(hub.database.parent.parent))      # not the test run's own settings folder
    done = hub.purge(status=0)
    assert "stay on this machine: postgresql-16 postgresql-client-16 postgresql-common\n" in done.stdout, done.stdout
    assert "postgresql-14" not in done.stdout
