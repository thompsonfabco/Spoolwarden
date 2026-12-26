"""`uninstall.sh --purge`: after the local Enterprise cluster is dropped, Spoolwarden's own two files and the folders that are
then empty go; everything else below /etc/postgresql stays and is named. The purge block runs as it is in the script; only the
commands that change the system are stand-ins.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from spoolwarden.enterprise.store import cluster

UNINSTALL = Path(__file__).resolve().parents[2] / "install/uninstall.sh"    # the script under test
CONF = f"conf.d/{cluster.CONF_DROPIN_NAME}"                                # the drop-in Spoolwarden writes
MARKER = ".fk-installed"                                                   # what tells Spoolwarden's own cluster
# the script needs bash and real links
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Windows: bash script execution tests run on Linux")

# What the real command does to the configuration folder (postgresql-common 257 and 297): it removes the files it knows, then
# only folders that are empty, and still ends with 0. It also ends with 0 when its `rm` of the data folder fails; the
# configuration then stays. HALF deletes a part of the data before it fails. CUT hangs up the uninstaller at that place, as a closed terminal does.
DROP = """\
#!/usr/bin/env bash
echo "drop $*" >> "${CALLS:?}"
[ -z "${DROP_EXIT:-}" ] || [ "${DROP_EXIT_FOR:-$2}" != "$2" ] || { echo "Error: could not stop server, aborting" >&2; exit "$DROP_EXIT"; }
conf="${PG_ETC:?}/${2:?}/${3:?}"
data=$(pg_conftool -s "$2" "$3" show data_directory)
[ "${CUT:-}" != before-drop ] || { kill -"${CUT_BY:-HUP}" "$PPID"; exit 1; }
[ -z "${BEFORE_DROP:-}" ] || eval "$BEFORE_DROP"
if [ -d "$data" ]; then
    [ -z "${KEEP_DATA:-}" ] || { echo "rm: cannot remove '$data': Read-only file system" >&2; exit 0; }
    [ "${MOUNT:-}" != "$data" ] || { rm -rf "$data"/*; echo "rm: cannot remove '$data': Device or resource busy" >&2; exit 0; }
    [ -z "${HALF:-}" ] || { rm -r "${data:?}/PG_VERSION" "${data:?}/global"; echo "rm: cannot remove '$data': Input/output error" >&2; exit 0; }
    rm -r "${data:?}" || exit 0
fi
[ "${CUT:-}" != data-gone ] || { kill -"${CUT_BY:-HUP}" "$PPID"; exit 1; }
for f in pg_hba.conf pg_ident.conf postgresql.conf start.conf environment pg_ctl.conf; do rm -f "$conf/$f"; done
rmdir "$conf"/* "$conf" "${PG_ETC:?}/${2:?}" 2>/dev/null
[ "${CUT:-}" != after-drop ] || kill -HUP "$PPID"
exit 0
"""
# the real command's answer for the one setting the uninstaller asks for
CONFTOOL = """\
#!/usr/bin/env bash
[ "$1 $4 $5" = "-s show data_directory" ] || exit 2
sed -n "s/^data_directory = '\\(.*\\)'$/\\1/p" "${PG_ETC:?}/$2/$3/postgresql.conf" 2>/dev/null | grep .
"""
# apt-get, which can fail, not know a package, or be cut off
APT = """\
#!/bin/sh
[ "${CUT:-}" != packages ] || { kill -HUP "$PPID"; exit 1; }
echo "apt $*" >> "$CALLS"
for p in ${APT_UNKNOWN:-}; do case " $* " in *" $p "*) echo "E: Unable to locate package $p" >&2; exit 100 ;; esac; done
exit "${APT_EXIT:-0}"
"""
# a disk is mounted at $MOUNT and nowhere else
MOUNTPOINT = """\
#!/bin/sh
for p; do :; done
[ -n "${MOUNT:-}" ] && [ "$p" = "$MOUNT" ]
"""
# every package is installed, except the ones apt-get does not know
DPKG_QUERY = """\
#!/bin/sh
for p; do :; done
case " ${APT_UNKNOWN:-} " in *" $p "*) exit 1 ;; esac
printf installed
"""


def default_signals() -> None:
    """A test run in the background ignores SIGINT, its children too, and bash cannot trap a signal that it found ignored."""
    for number in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(number, signal.SIG_DFL)


class Machine:
    """/etc/postgresql and /var/lib/postgresql below a temporary folder, and the uninstaller's two database blocks."""

    def __init__(self, tmp: Path):
        self.tmp, self.etc, self.var = tmp, tmp / "etc/postgresql", tmp / "var/lib/postgresql"
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        for name, text in {"pg_dropcluster": DROP, **dict.fromkeys(("systemctl", "groupdel"), "#!/bin/sh\n"),
                           "apt-get": APT, "dpkg-query": DPKG_QUERY, "pg_conftool": CONFTOOL, "mountpoint": MOUNTPOINT,
                           "getent": "#!/bin/sh\nexit 2\n"}.items():
            (bin_dir / name).write_text(text, encoding="utf-8", newline="\n")
            (bin_dir / name).chmod(0o755)
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CALLS": str(tmp / "calls"), "PG_ETC": str(self.etc),
                    "PG_VAR": str(self.var), "PG_COMMON_DIR": str(tmp / "etc/postgresql-common"), "SPOOLWARDEN_ETC": str(tmp / "etc/hub"),
                    "SYSTEMD_DIR": str(tmp / "etc/systemd/system"), "CREDSTORE_DIR": str(tmp / "etc/credstore"),
                    "TMPFILES_DIR": str(tmp / "etc/tmpfiles.d"), "RUN_DB_DIR": str(tmp / "run/db")}

    def add(self, name: str, *, own: bool = True, data: Path | None = None) -> Path:
        """A cluster `<major>/<name>` as pg_createcluster leaves it, with Spoolwarden's files when it is its own. Its data is in
        `data`, by default in the usual place."""
        folder = self.etc / name
        (folder / "conf.d").mkdir(parents=True)
        for file in ("postgresql.conf", "pg_hba.conf", "pg_ident.conf", "start.conf", "environment", "pg_ctl.conf"):
            (folder / file).write_text("x\n")
        data = data or self.var / name
        (folder / "postgresql.conf").write_text(f"data_directory = '{data}'\n")
        data.mkdir(parents=True)
        (data / "global").mkdir()
        (data / "global/pg_control").write_text("AAAAAAAA")     # the cluster's own identifier
        (data / "PG_VERSION").write_text(f"{folder.parent.name}\n")
        if own:
            (folder / MARKER).write_text(f"cluster=spoolwarden\ninstalled_packages=postgresql-{folder.parent.name} postgresql-common\n")
            (folder / CONF).write_text("# Spoolwarden\n")
        return folder

    def run(self, purge: bool = True, status: int = 0, **env: str) -> str:
        """The output of `script`, which must end with `status`."""
        done = subprocess.run(["bash", "-euo", "pipefail", "-c", self.script(purge)], env={**self.env, **env},
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, preexec_fn=default_signals)
        assert done.returncode == status, (done.stdout, done.stderr)
        return done.stdout

    def script(self, purge: bool = True) -> str:
        """The two blocks and, for a purge, the script's own last part."""
        text = UNINSTALL.read_text(encoding="utf-8")
        parts = ["check", "purge"] if purge else ["check"]
        script = "\n".join(text[text.index(f"# BEGIN enterprise-db {p}"):text.index(f"# END enterprise-db {p}")] for p in parts)
        if purge:
            end = text.index('else\n    echo "$REMOVED removed."')
            script += "REMOVED=Spoolwarden\n" + text[text.rindex("    done\n", 0, end) + 9:end] + "fi\n" + text[text.rindex('if [ -n "$REMOTE_DBA_DROP" ]'):]
            script = "if true; then\n" + script
        return script

    def calls(self) -> list[str]:
        return (self.tmp / "calls").read_text().splitlines()


DONE = "Spoolwarden removed, including all data.\n"             # the last line of a purge that saw the data go
# the last line of a purge that finds the settings gone and no note that the data was deleted
NOT_FOUND = "Spoolwarden removed. The database was not found: it may still be in another folder or on another disk.\n"
# the last line of a purge that finds nothing at all, as after an earlier one
NOTHING_HERE = ("Spoolwarden removed. No settings or database of it were found here: data that an earlier purge did not find may "
                "still be there.\n")

# the packages stay while a cluster that is not Spoolwarden's is on the machine
MAIN_KEEPS = ("Left the PostgreSQL packages: postgresql-16 postgresql-common. Other PostgreSQL clusters are on this "
              "machine: 17/main\n")


def someone_elses(data: Path) -> None:
    """Puts a photo in the place of the cluster's data."""
    shutil.rmtree(data / "global")
    (data / "PG_VERSION").unlink()
    (data / "photo").write_text("x\n")


def tree(folder: Path) -> dict[str, str]:
    """Every name below `folder` with its content, its link target or "folder"."""
    return {p.relative_to(folder).as_posix(): f"-> {os.readlink(p)}" if p.is_symlink() else "folder" if p.is_dir() else p.read_text()
            for p in sorted(folder.rglob("*"))}


@pytest.fixture
def machine(tmp_path):
    return Machine(tmp_path)


def test_purge_removes_its_own_two_files_and_the_empty_folders(machine):
    machine.add("16/spoolwarden")
    out = machine.run()
    drop, packages = machine.calls()
    assert drop == "drop --stop 16 spoolwarden" and packages.endswith(" remove -y -q postgresql-16 postgresql-common")
    assert tree(machine.etc) == {} and tree(machine.var) == {"16": "folder"}
    assert machine.etc.is_dir()                                 # the package's folder, not ours
    assert out == DONE


def test_purge_keeps_and_names_an_admins_file(machine):
    folder = machine.add("16/spoolwarden")
    (folder / "conf.d/99 admin.conf").write_text("work_mem = 8MB\n")
    out = machine.run()
    assert tree(machine.etc) == {"16": "folder", "16/spoolwarden": "folder", "16/spoolwarden/conf.d": "folder",
                                 "16/spoolwarden/conf.d/99 admin.conf": "work_mem = 8MB\n"}
    assert f"Left {folder}" in out and "conf.d/99\\ admin.conf" in out
    assert MARKER not in out and cluster.CONF_DROPIN_NAME not in out


def test_purge_touches_no_other_cluster(machine):
    machine.add("16/spoolwarden")
    machine.add("16/main")                                      # another cluster, even with files of the same names
    machine.add("17/spoolwarden", own=False)                    # the name is ours, the marker is missing
    (machine.etc / "17/spoolwarden" / CONF).write_text("someone's\n")
    before = {k: v for k, v in tree(machine.etc).items() if not k.startswith("16/spoolwarden")}
    data = {k: v for k, v in tree(machine.var).items() if not k.startswith("16/spoolwarden")}
    out = machine.run()
    assert tree(machine.etc) == before and tree(machine.var) == data
    assert [c for c in machine.calls() if c.startswith("drop")] == ["drop --stop 16 spoolwarden"]
    assert "Left PostgreSQL cluster 17/spoolwarden" in out


@pytest.mark.parametrize("failure", [{"DROP_EXIT": "1"}, {"KEEP_DATA": "1"}], ids=["drop-fails", "data-still-there"])
def test_purge_keeps_its_files_when_the_cluster_is_not_gone(machine, failure):
    folder = machine.add("16/spoolwarden")
    out = machine.run(status=1, **failure)
    assert (folder / MARKER).is_file() and (folder / CONF).is_file()
    assert tree(machine.var)["16/spoolwarden/PG_VERSION"] == "16\n"
    assert "Left PostgreSQL cluster 16/spoolwarden: it could not be removed completely" in out
    assert "including all data" not in out
    assert out.splitlines()[-1].startswith("Spoolwarden removed, but not all data: PostgreSQL cluster 16/spoolwarden is left.")
    assert not any(c.startswith("apt") for c in machine.calls())        # the cluster still needs them
    assert "Left the PostgreSQL packages: postgresql-16 postgresql-common" in out
    machine.run()                                                        # the next purge, with the cause gone, finishes
    assert tree(machine.etc) == {} and machine.calls()[-1].endswith(" remove -y -q postgresql-16 postgresql-common")


def test_a_cluster_that_is_left_keeps_the_packages_of_one_that_went(machine):
    """Both clusters name the shared packages, so none is removed while one of the two is left."""
    machine.add("15/spoolwarden")
    machine.add("16/spoolwarden")
    out = machine.run(status=1, DROP_EXIT="1", DROP_EXIT_FOR="16")
    assert not (machine.var / "15/spoolwarden").exists() and (machine.var / "16/spoolwarden").is_dir()
    assert all((machine.etc / f"{v}/spoolwarden" / MARKER).is_file() for v in (15, 16))     # the record of their packages
    assert not any(c.startswith("apt") for c in machine.calls())
    assert "PostgreSQL cluster 16/spoolwarden is left" in out and "15/spoolwarden" not in out
    assert machine.run() == DONE                                        # the next purge removes the packages of both
    assert machine.calls()[-1].endswith(" remove -y -q postgresql-15 postgresql-common postgresql-16")
    assert tree(machine.etc) == {}


def test_purge_without_the_drop_command_says_that_the_cluster_is_left(machine):
    folder = machine.add("16/spoolwarden")
    (machine.tmp / "bin/pg_dropcluster").unlink()
    out = machine.run(status=1)
    assert (folder / MARKER).is_file() and "PostgreSQL cluster 16/spoolwarden is left" in out


def test_moved_data_that_could_not_be_deleted_is_named_and_goes_with_the_next_purge(machine):
    """The data folder is not in the usual place, and the command ends with 0 although it deleted nothing."""
    data = machine.tmp / "disk 2/data"
    folder = machine.add("16/spoolwarden", data=data)
    for _ in range(2):
        out = machine.run(status=1, KEEP_DATA="1")
        assert (data / "PG_VERSION").is_file() and (folder / MARKER).is_file() and (folder / CONF).is_file()
        assert f"Left PostgreSQL cluster 16/spoolwarden: it could not be removed completely. Check its data first, in {data}." in out
        assert "including all data" not in out and "not Spoolwarden's" not in out
        assert not any(c.startswith("apt") for c in machine.calls())
    assert machine.run() == DONE
    assert not data.exists() and tree(machine.etc) == {}


@pytest.mark.parametrize("cut", ["before-drop", "data-gone", "after-drop", "packages"])
def test_a_purge_that_was_cut_off_is_finished_by_the_next_one(machine, cut):
    data = machine.tmp / "disk/data"
    folder = machine.add("16/spoolwarden", data=data)
    assert "removed" not in machine.run(status=-signal.SIGHUP, CUT=cut)
    assert (folder / MARKER).is_file()
    if cut == "packages":                                       # PostgreSQL's commands may not work any more by then
        for name in ("pg_dropcluster", "pg_conftool"):
            (machine.tmp / "bin" / name).write_text("#!/bin/sh\nexit 127\n")
    assert machine.run() == DONE
    assert not data.exists() and tree(machine.etc) == {}
    assert machine.calls()[-1].endswith(" remove -y -q postgresql-16 postgresql-common")


def test_packages_that_could_not_be_removed_are_named_and_go_with_the_next_purge(machine):
    folder = machine.add("16/spoolwarden")
    out = machine.run(status=1, APT_EXIT="100")
    assert (folder / MARKER).is_file() and not (machine.var / "16/spoolwarden").exists()
    assert "Left the PostgreSQL packages: postgresql-16 postgresql-common\n" in out
    assert out.splitlines()[-1].startswith("Spoolwarden removed, including all data, but not the PostgreSQL packages: postgresql-16 ")
    assert machine.run() == DONE
    assert tree(machine.etc) == {} and machine.calls()[-1].endswith(" remove -y -q postgresql-16 postgresql-common")


def test_a_package_that_is_gone_does_not_keep_the_others(machine):
    """apt-get refuses the whole list when it does not know one name in it."""
    machine.add("16/spoolwarden")
    assert machine.run(APT_UNKNOWN="postgresql-16") == DONE
    assert machine.calls()[-1].endswith(" remove -y -q postgresql-common") and tree(machine.etc) == {}
    machine.add("16/spoolwarden")
    assert machine.run(APT_UNKNOWN="postgresql-16 postgresql-common") == DONE


@pytest.mark.parametrize("linked", ["data", "above", "pg_wal", "tablespace"])
def test_data_behind_a_link_is_kept_and_named(machine, linked):
    folder, usual, outside = machine.add("16/spoolwarden"), machine.var / "16/spoolwarden", machine.tmp / "other disk"
    at = {"data": usual, "above": usual.parent, "pg_wal": usual / "pg_wal", "tablespace": usual / "pg_tblspc/16400"}[linked]
    if at.exists():
        at.rename(outside)
    else:
        at.parent.mkdir(exist_ok=True)
        outside.mkdir()
        (outside / "segment").write_text("rows\n")
    at.symlink_to(outside)
    before, settings = tree(outside), {k: v for k, v in tree(folder).items() if k != MARKER}
    for _ in range(2):
        out = machine.run(status=1)
        assert tree(outside) == before and at.is_symlink()
        assert {k: v for k, v in tree(folder).items() if k != MARKER} == settings and (folder / MARKER).is_file()
        assert "Left PostgreSQL cluster 16/spoolwarden: its data in " in out and f"\n  {outside}" in out
        assert "When that folder is gone or empty, run: pg_dropcluster 16 spoolwarden." in out
        assert "including all data" not in out
    assert not (machine.tmp / "calls").exists()                 # nothing was dropped, no package removed


@pytest.mark.parametrize("ours", ["same", "contains", "inside", "link"])
def test_data_that_is_another_clusters_too_is_never_dropped(machine, ours):
    foreign = machine.tmp / "disk/foreign"
    machine.add("17/main", data=foreign)
    folder, own = machine.add("16/spoolwarden"), machine.var / "16/spoolwarden"
    named = {"same": foreign, "contains": foreign.parent, "inside": foreign / "ours", "link": machine.tmp / "link"}[ours]
    if ours == "link":
        named.symlink_to(foreign)
    named.mkdir(exist_ok=True)
    (named / "PG_VERSION").write_text("16\n")
    (folder / "postgresql.conf").write_text(f"data_directory = '{named}'\n")
    before, settings = tree(machine.tmp / "disk"), tree(machine.etc)
    for _ in range(2):
        out = machine.run(status=1)
        assert f"Left PostgreSQL cluster 16/spoolwarden: its data folder {named} is, contains or lies inside {foreign}, " in out
        assert "of PostgreSQL cluster 17/main." in out and "including all data" not in out
        assert tree(machine.tmp / "disk") == before and tree(machine.etc) == settings
        assert not (machine.tmp / "calls").exists()             # nothing was dropped, no package removed
    (folder / "postgresql.conf").write_text(f"data_directory = '{own}'\n")
    assert machine.run() == MAIN_KEEPS + DONE
    assert tree(machine.tmp / "disk") == before and not own.exists() and not folder.exists()


@pytest.mark.parametrize("unread", ["settings", "list"])
def test_other_clusters_that_cannot_be_read_stop_the_drop(machine, unread):
    folder, other = machine.add("16/spoolwarden"), machine.add("17/main")
    if unread == "settings":
        (other / "postgresql.conf").write_text("port = 5433\n")
    else:
        (machine.tmp / "bin/find").write_text("#!/bin/sh\nexit 1\n")
        (machine.tmp / "bin/find").chmod(0o755)
    out = machine.run(status=1)
    data = machine.var / "16/spoolwarden"
    assert f"Left PostgreSQL cluster 16/spoolwarden: its data folder is {data}, and the " in out
    assert ("PostgreSQL cluster 17/main cannot be read" if unread == "settings" else "could not be listed") in out
    assert (data / "PG_VERSION").is_file() and (folder / MARKER).is_file() and not (machine.tmp / "calls").exists()


def test_a_folder_with_a_similar_name_is_not_another_clusters(machine):
    machine.add("16/spoolwarden")
    machine.add("17/main", data=machine.var / "16/spoolwarden2")
    assert machine.run() == MAIN_KEEPS + DONE
    assert (machine.var / "16/spoolwarden2/PG_VERSION").is_file() and not (machine.var / "16/spoolwarden").exists()


def test_an_empty_mount_is_left_and_the_purge_finishes(machine):
    """rm cannot delete a mount point, and the command then keeps all settings."""
    data = machine.tmp / "disk"
    machine.add("16/spoolwarden", data=data)
    assert machine.run(MOUNT=str(data)) == f"Left {data}: it is an empty mount and belongs to the administrator.\n" + DONE
    assert tree(data) == {} and data.is_dir()
    assert tree(machine.etc) == {} and machine.calls()[-1].endswith(" remove -y -q postgresql-16 postgresql-common")


@pytest.mark.parametrize("holds", ["nothing", "lost+found"])
def test_an_empty_mount_where_no_data_was_seen_stops_the_purge(machine, holds):
    """The data may be on another disk, or under the mount."""
    data = machine.tmp / "disk"
    folder = machine.add("16/spoolwarden", data=data)
    someone_elses(data)
    (data / "photo").unlink()
    if holds == "lost+found":
        (data / holds).mkdir()
    out = machine.run(status=1, MOUNT=str(data))
    assert f"its data is not in {data}. Is the disk mounted? When its data is deleted, unmount {data} and purge again\n" in out
    assert "pg_dropcluster" not in out                          # it would delete what lies under the mount
    assert "all data:" in out and "including" not in out and not (machine.tmp / "calls").exists()
    assert (folder / "postgresql.conf").is_file() and (folder / MARKER).is_file()


@pytest.mark.parametrize("record", ["sound", "empty"])
def test_an_empty_folder_is_removed_before_the_drop_by_hand(machine, record):
    """pg_dropcluster refuses a data folder that belongs to root, as the folder under a mount often does."""
    folder, data = machine.add("16/spoolwarden"), machine.var / "16/spoolwarden"
    shutil.rmtree(data)
    data.mkdir()
    if record == "empty":
        (folder / MARKER).write_text("")
    assert f", remove the empty folder {data} and run: pg_dropcluster 16 spoolwarden" in machine.run(status=1)
    data.rmdir()
    subprocess.run(["pg_dropcluster", "--stop", "16", "spoolwarden"], env=machine.env, check=True)
    assert machine.run().endswith(NOT_FOUND) and tree(machine.etc) == {}


def test_an_empty_mount_does_not_stop_the_purge_after_a_failed_one(machine):
    data = machine.tmp / "disk"
    folder = machine.add("16/spoolwarden", data=data)
    machine.run(status=1, MOUNT=str(data), APT_EXIT="100")
    assert (folder / MARKER).is_file() and not (folder / "postgresql.conf").exists()
    assert machine.run(MOUNT=str(data)).endswith(DONE) and tree(machine.etc) == {} and data.is_dir()


def test_a_mount_that_holds_anything_else_stops_the_purge(machine):
    data = machine.tmp / "disk"
    folder = machine.add("16/spoolwarden", data=data)
    someone_elses(data)
    out = machine.run(status=1, MOUNT=str(data))
    assert "PostgreSQL cluster 16/spoolwarden is left" in out and "empty mount" not in out
    assert tree(data) == {"photo": "x\n"} and (folder / "postgresql.conf").is_file() and (folder / MARKER).is_file()
    assert not (machine.tmp / "calls").exists()


@pytest.mark.parametrize("then", ["emptied", "folder moved"])
def test_files_that_are_not_the_clusters_are_never_at_risk(machine, then):
    """pg_dropcluster deletes the whole data folder, so the output must not name it while such files are in there."""
    data, away = machine.tmp / "disk/data", machine.tmp / "away"
    folder = machine.add("16/spoolwarden", data=data)
    someone_elses(data)
    for _ in range(2):
        out = machine.run(status=1)
        assert f"its data is not in {data}. The files in that folder are not from this cluster, and nothing there was deleted." in out
        assert "Move them away, then purge again." in out and "pg_dropcluster" not in out
        assert tree(data) == {"photo": "x\n"} and (folder / MARKER).is_file() and (folder / "postgresql.conf").is_file()
        assert not (machine.tmp / "calls").exists()
    (data / "photo" if then == "emptied" else data).rename(away)
    assert f"its data is not in {data}. Is the disk mounted?" in machine.run(status=1)
    (folder / "postgresql.conf").unlink()                       # as pg_dropcluster does, run by hand
    assert machine.run() == NOT_FOUND and tree(machine.etc) == {}
    assert away.exists()


def test_files_that_are_not_the_clusters_behind_a_link_are_never_at_risk(machine):
    data, outside = machine.var / "16/spoolwarden", machine.tmp / "other disk"
    machine.add("16/spoolwarden")
    someone_elses(data)
    data.parent.rename(outside)
    data.parent.symlink_to(outside)
    out = machine.run(status=1)
    assert "The files there are not from this cluster: move them away, then purge again." in out
    assert "pg_dropcluster" not in out and (outside / "spoolwarden/photo").is_file()


@pytest.mark.parametrize("gone", [("pg_dropcluster",), ("pg_dropcluster", "pg_conftool")], ids=["drop", "both"])
def test_missing_commands_are_named_with_their_package(machine, gone):
    machine.add("16/spoolwarden")
    out = machine.run(status=1, PATH=without(machine, *gone))
    assert "install the package postgresql-common, then purge again" in out and "run: pg_dropcluster" not in out
    assert machine.run() == DONE


def test_a_copy_of_our_own_settings_is_named_as_a_copy(machine):
    folder = machine.add("16/spoolwarden")
    copy = folder.with_name("spoolwarden.bak")
    shutil.copytree(folder, copy)
    out = machine.run(status=1)
    assert f"If {copy} is only a copy of Spoolwarden's settings, remove that copy." in out
    shutil.rmtree(copy)
    assert machine.run() == DONE


def test_data_that_is_not_where_the_settings_say_is_not_called_gone(machine):
    """As with a disk that is not mounted: nothing shows that the data was deleted."""
    data = machine.tmp / "disk/data"
    folder = machine.add("16/spoolwarden", data=data)
    data.rename(machine.tmp / "away")
    out = machine.run(status=1)
    assert f"its data is not in {data}. Is the disk mounted?" in out and "including all data" not in out
    assert (folder / MARKER).is_file() and (folder / "postgresql.conf").is_file()
    (machine.tmp / "away").rename(data)
    assert machine.run() == DONE
    assert not data.exists() and tree(machine.etc) == {}


def test_settings_that_do_not_name_the_data_keep_the_cluster(machine):
    folder = machine.add("16/spoolwarden")
    (folder / "postgresql.conf").write_text("port = 5432\n")
    out = machine.run(status=1)
    assert f"its data folder cannot be read from {folder}/postgresql.conf" in out
    assert (folder / MARKER).is_file() and not (machine.tmp / "calls").exists()


def test_a_purge_after_an_older_one_finishes(machine):
    """The cluster is gone, the two files are left, as an older uninstaller did. The real command accepts that and ends with 0."""
    folder = machine.etc / "16/spoolwarden"
    (folder / "conf.d").mkdir(parents=True)
    (folder / MARKER).write_text("installed_packages=\n")
    (folder / CONF).write_text("# Spoolwarden\n")
    assert machine.run() == NOT_FOUND
    assert tree(machine.etc) == {}


@pytest.mark.parametrize("linked", ["conf.d", "spoolwarden", "version"])
def test_purge_follows_no_linked_folder(machine, linked):
    folder = machine.add("16/spoolwarden")
    at = {"conf.d": folder / "conf.d", "spoolwarden": folder, "version": folder.parent}[linked]
    outside = machine.tmp / "outside"
    at.rename(outside)
    at.symlink_to(outside)
    own = {k: v for k, v in tree(outside).items() if k.endswith((MARKER, cluster.CONF_DROPIN_NAME))}
    assert own
    behind = linked != "conf.d"                                 # the marker is behind the link: without a note nothing is deleted
    data = machine.var / "16/spoolwarden/PG_VERSION"
    out = machine.run(status=int(behind))
    assert data.exists() == behind and (f"its record {folder / MARKER} is empty, is a link or" in out) == behind
    assert {k: v for k, v in tree(outside).items() if k in own} == own
    assert at.is_symlink()
    assert behind or f"Left {folder}" in out


@pytest.mark.parametrize("name", [MARKER, CONF])
def test_purge_leaves_a_link_in_the_place_of_its_file(machine, name):
    folder = machine.add("16/spoolwarden")
    target = machine.tmp / "target"
    (folder / name).rename(target)
    (folder / name).symlink_to(target)
    text = target.read_text()
    out = machine.run(status=int(name == MARKER))
    assert (machine.var / "16/spoolwarden/PG_VERSION").exists() == (name == MARKER)
    assert target.read_text() == text and (folder / name).is_symlink()
    assert name in out


@pytest.mark.parametrize("record", ["empty", "link", "linked folder"])
def test_the_words_about_an_unusable_record_lead_to_the_end(machine, record):
    """The owner checks the data, drops the settings with the named command and purges again."""
    folder, data, outside = machine.add("16/spoolwarden"), machine.var / "16/spoolwarden", machine.tmp / "outside"
    if record == "empty":
        (folder / MARKER).write_text("")
    else:
        at = folder / MARKER if record == "link" else folder
        at.rename(outside)
        at.symlink_to(outside)
    out = machine.run(status=1)
    assert f"check its data folder {data} by hand. When that folder is gone or empty, run: pg_dropcluster 16 spoolwarden. Then purge again\n" in out
    assert (data / "PG_VERSION").is_file() and not (machine.tmp / "calls").exists()
    shutil.rmtree(data)
    subprocess.run(["pg_dropcluster", "--stop", "16", "spoolwarden"], env=machine.env, check=True)
    calls = machine.calls()
    for _ in range(2):
        out = machine.run()
        assert out.endswith(NOT_FOUND) and "including all data" not in out
        if record == "empty":
            break
    why = {"empty": "is empty and does not name them", "link": "is a link, and what is behind it is not trusted",
           "linked folder": "is reached through a link, and what is behind it is not trusted"}[record]
    assert f"The PostgreSQL packages of cluster 16/spoolwarden stay: its record {folder / MARKER} {why}.\n" in out
    assert machine.calls() == calls
    assert tree(machine.etc) == {} if record == "empty" else os.path.lexists(at) and outside.exists()


@pytest.mark.parametrize("record", ["empty", "link"])
@pytest.mark.parametrize("ours", ["same", "contains", "inside"])
def test_an_unusable_record_never_calls_another_clusters_folder_its_own(machine, ours, record):
    """The named command and the advice to empty the folder would both delete the other cluster's data."""
    foreign = machine.tmp / "disk/foreign"
    machine.add("17/main", data=foreign)
    folder = machine.add("16/spoolwarden")
    named = {"same": foreign, "contains": foreign.parent, "inside": foreign / "ours"}[ours]
    named.mkdir(exist_ok=True)
    (folder / "postgresql.conf").write_text(f"data_directory = '{named}'\n")
    if record == "empty":
        (folder / MARKER).write_text("")
    else:
        (folder / MARKER).rename(machine.tmp / "target")
        (folder / MARKER).symlink_to(machine.tmp / "target")
    before = tree(machine.tmp / "disk")
    out = machine.run(status=1)
    assert f"its data folder {named} is, contains or lies inside {foreign}, the data folder of PostgreSQL cluster 17/main." in out
    assert "Warning: do not empty that folder" in out and f"Its record {folder / MARKER} is empty, is a link or" in out
    assert "pg_dropcluster" not in out and "gone or empty" not in out
    assert tree(machine.tmp / "disk") == before and not (machine.tmp / "calls").exists()


@pytest.mark.parametrize("at", ["mount", "no commands"])
def test_the_words_about_an_unusable_record_fit_the_machine(machine, at):
    folder, data = machine.add("16/spoolwarden"), machine.var / "16/spoolwarden"
    (folder / MARKER).write_text("")
    if at == "mount":
        out = machine.run(status=1, MOUNT=str(data))
        assert f"by hand. When that folder is gone or empty, unmount {data} and purge again\n" in out
    else:
        out = machine.run(status=1, PATH=without(machine, "pg_dropcluster"))
        assert "by hand. PostgreSQL's commands are missing: install the package postgresql-common, then purge again\n" in out
    assert "pg_dropcluster" not in out and (data / "PG_VERSION").is_file()


@pytest.mark.parametrize("named", ["by the other record", "by none", "but left"])
def test_packages_are_said_to_stay_only_when_they_do(machine, named):
    """One cluster has no usable record; the packages in the other one's record go in the same purge."""
    folder, other = machine.add("16/spoolwarden"), machine.add("17/spoolwarden")
    (folder / MARKER).write_text("")
    (folder / "postgresql.conf").unlink()
    shutil.rmtree(machine.var / "16/spoolwarden")
    packages = "postgresql-17" if named == "by none" else "postgresql-16 postgresql-17"
    (other / MARKER).write_text(f"installed_packages={packages}\n")
    (machine.tmp / "bin/dpkg-query").write_text(                # what apt-get removed is not installed any more
        '#!/bin/sh\nfor p; do :; done\n! grep -q "^apt .* remove .* $p\\( \\|$\\)" "$CALLS" || exit 1\nprintf installed\n')
    out = machine.run(status=int(named == "but left"), **({"KEEP_DATA": "1"} if named == "but left" else {}))
    assert ("The PostgreSQL packages of cluster 16/spoolwarden stay: " in out) == (named != "by the other record")
    assert any(c.startswith("apt") for c in machine.calls()) == (named != "but left")


def test_an_unusable_record_without_settings_is_not_the_end_while_data_is_there(machine):
    folder = machine.add("16/spoolwarden")
    (folder / MARKER).write_text("")
    (folder / "postgresql.conf").unlink()
    assert f"Check its data first, in {machine.var / '16/spoolwarden'}." in machine.run(status=1)
    assert (machine.var / "16/spoolwarden/PG_VERSION").is_file() and (folder / MARKER).is_file()


@pytest.mark.parametrize("record", ["sound", "empty"])
def test_the_purge_after_one_that_did_not_find_the_database_does_not_say_all_data(machine, record):
    """The first one removes the record, so the second one cannot know of the data folder."""
    data = machine.tmp / "disk/data"
    folder = machine.add("16/spoolwarden", data=data)
    if record == "empty":
        (folder / MARKER).write_text("")
    for name in ("postgresql.conf", "pg_hba.conf", "pg_ident.conf", "start.conf", "environment", "pg_ctl.conf"):
        (folder / name).unlink()                                # what pg_dropcluster does, run by hand
    (machine.tmp / "etc/hub").mkdir()
    assert machine.run().endswith(NOT_FOUND) and tree(machine.etc) == {}
    (machine.tmp / "etc/hub").rmdir()                           # an earlier line of the script does that
    for _ in range(2):
        assert machine.run() == NOTHING_HERE
    assert (data / "PG_VERSION").is_file()


def test_a_purge_without_a_local_database_says_all_data(machine):
    machine.etc.mkdir(parents=True)
    (machine.tmp / "etc/hub").mkdir()
    assert machine.run() == DONE


def test_without_purge_nothing_changes(machine):
    machine.add("16/spoolwarden")
    before = tree(machine.tmp / "etc"), tree(machine.var)
    machine.run(purge=False)
    assert (tree(machine.tmp / "etc"), tree(machine.var)) == before


def test_data_that_someone_else_removed_after_a_failed_purge_is_not_called_gone(machine):
    """It may have been moved away, or its disk is not mounted."""
    data = machine.tmp / "disk/data"
    folder = machine.add("16/spoolwarden", data=data)
    machine.run(status=1, KEEP_DATA="1")
    note = (folder / MARKER).read_text()
    data.rename(machine.tmp / "away")
    out = machine.run(status=1)
    assert f"its data is not found, and nothing was deleted. Is the disk mounted? An earlier purge saw it in {data}, on the disk" in out
    assert (folder / MARKER).read_text() == note and (folder / "postgresql.conf").is_file()
    (machine.tmp / "away").rename(data)
    assert machine.run() == DONE and not data.exists()


@pytest.mark.parametrize("signal_name", ["INT", "TERM", "KILL"])
def test_only_a_noted_deletion_counts(machine, signal_name):
    """A purge that is hung up still notes what it deleted. One that is killed cannot, and the next one does not guess."""
    data = machine.tmp / "disk/data"
    folder = machine.add("16/spoolwarden", data=data)
    machine.run(status=-getattr(signal, f"SIG{signal_name}"), CUT="data-gone", CUT_BY=signal_name)
    assert not data.exists() and ("data_gone=1" in (folder / MARKER).read_text()) == (signal_name != "KILL")
    if signal_name != "KILL":
        assert machine.run() == DONE and tree(machine.etc) == {}
        return
    assert "its data is not found" in machine.run(status=1)
    (folder / "postgresql.conf").unlink()                       # as pg_dropcluster does, run by hand
    assert "The database was not found" in machine.run() and tree(machine.etc) == {}


@pytest.mark.parametrize("wrong", ["version", "control missing", "control too short"])
def test_the_first_purge_deletes_only_a_folder_of_this_cluster(machine, wrong):
    data = machine.tmp / "disk/data"
    folder = machine.add("16/spoolwarden", data=data)
    (data / "photo").write_text("x")
    at, text = {"version": ("PG_VERSION", "14\n"), "control missing": ("global/pg_control", None),
                "control too short": ("global/pg_control", "AAA")}[wrong]
    (data / at).unlink()
    if text:
        (data / at).write_text(text)
    before = tree(data)
    for _ in range(2):
        out = machine.run(status=1)
        assert f"nothing proves that {data} is its data folder: its {at} " in out and "run: pg_dropcluster 16 spoolwarden" in out
        assert tree(data) == before and (folder / "postgresql.conf").is_file() and not (machine.tmp / "calls").exists()


def test_files_of_others_beside_half_deleted_data_stay_and_are_named(machine):
    """Without the cluster's identifier only PostgreSQL's own names are deleted."""
    data = machine.tmp / "disk/data"
    machine.add("16/spoolwarden", data=data)
    for name in ("base", "pg_wal", "my photos"):
        (data / name).mkdir()
        (data / name / "file").write_text("x")
    machine.run(status=1, HALF="1")
    out = machine.run(status=1)
    assert f"what was left of its data in {data} was deleted. These files there are not PostgreSQL's and stay." in out
    assert "\n  my\\ photos\n" in out and tree(data) == {"my photos": "folder", "my photos/file": "x"}
    assert "Move them away, and the next purge finishes" in machine.run(status=1) and (data / "my photos/file").is_file()
    shutil.rmtree(data / "my photos")
    assert machine.run() == DONE and not data.exists() and tree(machine.etc) == {}


def test_every_folder_and_file_of_a_new_cluster_has_a_known_name(tmp_path):
    """The list against what initdb makes, when PostgreSQL is installed."""
    tools = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"))
    if not tools or os.geteuid() == 0:
        pytest.skip("PostgreSQL is not installed, or this is root, for whom initdb does not run")
    subprocess.run([tools[-1], "-N", "-D", tmp_path / "pg"], check=True, capture_output=True)
    made = {p.name for p in (tmp_path / "pg").iterdir()}
    text = UNINSTALL.read_text(encoding="utf-8")
    known = text.split('PG_OWN_NAMES="')[1].split('"')[0].split()
    assert made <= set(known)


def test_a_note_of_an_older_version_proves_nothing(machine):
    """It names the folder and the mount point only."""
    data = machine.tmp / "disk/data"
    folder = machine.add("16/spoolwarden", data=data)
    note = (folder / MARKER).read_text() + f"data_folder={data}\ndata_mount=/\n"
    (folder / MARKER).write_text(note)
    for _ in range(2):
        out = machine.run(status=1)
        assert f"nothing proves that {data} is still the folder" in out and "does not say enough about it" in out
        assert (data / "PG_VERSION").is_file() and (folder / MARKER).read_text() == note and "including all data" not in out
        assert "When that folder is gone or empty, run: pg_dropcluster 16 spoolwarden" in out
        assert not (machine.tmp / "calls").exists()


def test_a_cluster_installed_again_after_a_purge_is_seen_for_the_first_time(machine):
    """Only the packages failed, so the marker stayed, and the installer keeps a marker that is there."""
    folder = machine.add("16/spoolwarden")
    machine.run(status=1, APT_EXIT="100")
    note = (folder / MARKER).read_text()
    shutil.rmtree(folder)
    machine.add("16/spoolwarden")
    (folder / MARKER).write_text(note)
    out = machine.run(status=1, DROP_EXIT="1")
    assert "could not be removed completely" in out and "settings_gone" not in (folder / MARKER).read_text()
    assert machine.run() == DONE and tree(machine.etc) == {} and not (machine.var / "16/spoolwarden").exists()


def test_files_put_into_the_empty_folder_after_the_data_went_are_kept(machine):
    """The first purge deletes the data and cannot remove the folder itself."""
    data = machine.tmp / "disk"
    folder = machine.add("16/spoolwarden", data=data)
    drop = machine.tmp / "bin/pg_dropcluster"
    real = drop.read_text()
    drop.write_text('#!/bin/sh\necho "drop" >> "$CALLS"\nrm -rf "${DISK:?}/PG_VERSION" "${DISK:?}/global"\n')
    machine.run(status=1, DISK=str(data))
    assert "data_gone=1" in (folder / MARKER).read_text()
    drop.write_text(real)
    (data / "photo").write_text("x")
    out = machine.run(status=1)
    assert "Move them away, and the next purge finishes" in out and (data / "photo").is_file()
    (data / "photo").unlink()
    assert machine.run() == DONE and not data.exists()


def without(machine: Machine, *gone: str) -> str:
    """A search path that leads to every command but `gone`: the host may have the real ones."""
    tools = machine.tmp / "tools"
    tools.mkdir()
    for folder in machine.env["PATH"].split(":"):
        for tool in Path(folder).glob("*"):
            if tool.name not in gone and not os.path.lexists(tools / tool.name):
                (tools / tool.name).symlink_to(tool)
    return str(tools)


# Shell helpers of the cases with real disks. $AT is a folder, $DATA ($AT/pg) the data folder; the cluster is there at the start.
DISK_TOOLS = """\
purge() { bash -euo pipefail "$PURGE" || true; echo ==; }
failed() { DROP_EXIT=1 purge; }                                     # a purge that sees the data and cannot drop it
database() { mkdir -p "$1/global"; echo 16 > "$1/PG_VERSION"; printf '%s' "${2:-AAAAAAAA}" > "$1/global/pg_control"; }
cut() { CUT=$1 purge; }                                             # a purge that is hung up there
not_found() { purge | tee "$AT.out"; grep -q "its data is not found" "$AT.out"; kept "$MARK" "$CONF/postgresql.conf"; }
copy_above() { tmpfs "$AT.2"; cp -a "$DATA" "$AT.2"; mount --bind "$AT.2" "$AT"; }
full_settings() { mkdir "$AT.3"; mount -t tmpfs -o size=64k disk "$AT.3"; cp -a "$CONF/." "$AT.3"; mount --bind "$AT.3" "$CONF"; head -c 1M /dev/zero > "$CONF/full" 2>/dev/null || true; }
no_disk_folder() { mkdir -p "$DATA"; }
# what an owner does who follows the words of the last purge: the named command as it is, after the unmounting that is asked for
follow() { purge | tee "$AT.out"; ! grep -q "unmount $DATA" "$AT.out" || umount "$DATA"
    ! grep -q "run: pg_dropcluster 16 spoolwarden" "$AT.out" || pg_dropcluster --stop 16 spoolwarden; }
finished() { purge | tee "$AT.out"; grep -q "^Spoolwarden removed. The database was not found" "$AT.out"; gone "$MARK" "$CONF"; }
photo() { mkdir -p "$1"; echo x > "$1/photo"; }
no_data() { rm -r "${DATA:?}"; }                                    # the cluster will be on a disk instead
no_files() { rm -rf "${DATA:?}/PG_VERSION" "${DATA:?}/global" "${DATA:?}/base"; }
kept() { for f; do test -f "$f" || { echo "lost: $f" >&2; exit 9; }; done; }
gone() { for f; do test ! -e "$f" || { echo "still there: $f" >&2; exit 9; }; done; }
tmpfs() { mkdir -p "$1"; mount -t tmpfs disk "$1"; }
image() { truncate -s "$3" "$2"; "mkfs.$1" -q "$2"; }
attach() { mount "$(losetup --show -f "$1")" "$2"; }                # a loop device of its own for each mount
detach() { local dev; dev=$(findmnt -nro SOURCE --mountpoint "$1"); umount "$1"; losetup -d "${dev%%[*}"; }
"""
# a disk that is taken off with its mount point and comes back; the bind mount keeps it alive in between
OFF = ("no_data; tmpfs $AT; database $DATA; mkdir $AT.2; mount --bind $AT $AT.2; {first}; umount $AT; rmdir $AT; not_found;"
       " mkdir $AT; mount --bind $AT.2 $AT; purge; gone $DATA")
# What happens between the purges, and whether the closing line of each purge says that all data is gone.
DISK_CASES = {
    # the same disk and the same folder: the next purge finishes by itself
    "ordinary": ("purge; gone $DATA", [True]),
    "failed, then again": ("failed; purge; gone $DATA", [False, True]),
    "half deleted": ("HALF=1 purge; kept $DATA/base/rest; purge; gone $DATA", [False, True]),
    "same tmpfs": ("no_data; tmpfs $AT; database $DATA; failed; purge; gone $DATA", [False, True]),
    "own mount": ("no_files; tmpfs $DATA; database $DATA; failed; APT_EXIT=100 purge; gone $DATA/PG_VERSION; purge", [False, True, True]),
    "same folder bound": ("failed; mkdir $AT.2; mount --bind $AT $AT.2; mount --bind $AT.2 $AT; purge; gone $DATA", [False, True]),
    "disk taken off again": ("failed; tmpfs $AT; photo $DATA; purge; kept $DATA/photo; umount $AT; purge; gone $DATA",
                             [False, False, True]),
    "other disk after the data went": ("APT_EXIT=100 purge; tmpfs $AT; purge", [True, True]),
    # another disk
    "other disk above": ("no_data; tmpfs $AT; database $DATA; failed; umount $AT; tmpfs $AT; photo $DATA; purge; kept $DATA/photo",
                         [False, False]),
    "other disk at the folder": ("no_files; tmpfs $DATA; database $DATA; failed; umount $DATA; tmpfs $DATA; photo $DATA; purge;"
                                 " kept $DATA/photo", [False, False]),
    "disk on top of a disk": ("no_data; tmpfs $AT; database $DATA; failed; tmpfs $AT; photo $DATA; purge; kept $DATA/photo;"
                              " umount $AT; kept $DATA/PG_VERSION; purge; gone $DATA", [False, False, True]),
    "other empty disk above": ("failed; tmpfs $AT; purge; umount $AT; kept $DATA/PG_VERSION; purge; gone $DATA", [False, False, True]),
    "other empty disk at the folder": ("failed; tmpfs $DATA; purge; umount $DATA; kept $DATA/PG_VERSION", [False, False]),
    "disk not mounted": ("no_data; tmpfs $AT; database $DATA; failed; umount $AT; not_found", [False, False]),
    # the mount point is gone too, and the disk comes back later: mounted elsewhere first, so that it lives on
    "disk off, mount point gone, after a failed drop": (OFF.format(first="failed"), [False, False, True]),
    "disk off, mount point gone, after a cut": (OFF.format(first="cut before-drop"), [False, False, True]),
    "disk at the folder off, mount point gone": (
        "no_files; tmpfs $DATA; database $DATA; mkdir $AT.2; mount --bind $DATA $AT.2; failed; umount $DATA; rmdir $DATA; not_found;"
        " mkdir $DATA; mount --bind $AT.2 $DATA; purge; gone $DATA/PG_VERSION", [False, False, True]),
    "disk off before the first purge, mount point gone": ("no_data; rmdir $AT; purge; kept $CONF/postgresql.conf", [False]),
    # the words of the output are followed, and files of others lie under an empty mount
    "empty disk over a photo, first purge": ("no_files; photo $DATA; tmpfs $DATA; follow; kept $DATA/photo; follow; kept $DATA/photo;"
                                             " mv $DATA/photo $AT; follow; finished; kept $AT/photo", [False] * 4),
    "empty disk over a photo, later purge": ("failed; no_data; photo $DATA; tmpfs $DATA; follow; kept $DATA/photo; purge;"
                                             " kept $DATA/photo; mv $DATA/photo $AT; follow; finished; kept $AT/photo", [False] * 5),
    "empty disk over the data": ("tmpfs $DATA; follow; kept $DATA/PG_VERSION; purge; gone $DATA", [False, True]),
    "marker emptied, empty disk over a photo": ("no_files; photo $DATA; : > $MARK; tmpfs $DATA; follow; kept $DATA/photo;"
                                                " mv $DATA/photo $AT; follow; finished; kept $AT/photo", [False] * 3),
    # the folder is the same, but someone else uses it now
    "emptied and used again": ("failed; no_files; photo $DATA; purge; kept $DATA/photo", [False, False]),
    "half deleted, the rest removed, used again": ("HALF=1 purge; rm -r ${DATA:?}/base; photo $DATA; purge; kept $DATA/photo", [False, False]),
    # the marker is a link, empty or damaged
    "marker is a link, copy above": ("mv $MARK $AT.mark; ln -s $AT.mark $MARK; failed; copy_above; purge; kept $DATA/PG_VERSION",
                                     [False, False]),
    "marker is a link, photo above": ("mv $MARK $AT.mark; ln -s $AT.mark $MARK; failed; tmpfs $AT; photo $DATA; purge; kept $DATA/photo",
                                      [False, False]),
    "marker is a link, ordinary": ("mv $MARK $AT.mark; ln -s $AT.mark $MARK; purge; kept $DATA/PG_VERSION; rm $MARK; mv $AT.mark $MARK;"
                                   " purge; gone $DATA", [False, True]),
    "marker emptied, copy above": ("failed; : > $MARK; copy_above; purge; kept $DATA/PG_VERSION", [False, False]),
    "marker cut inside data_id, copy above": ("failed; sed -i -E '/^data_(system|changed)/d; s/^(data_id=.{10}).*/\\1/' $MARK; copy_above;"
                                              " purge; kept $DATA/PG_VERSION", [False, False]),
    "marker cut after data_folder, copy above": ("failed; sed -i -E '/^data_(id|mount|system|changed)/d' $MARK; copy_above; purge;"
                                                 " kept $DATA/PG_VERSION", [False, False]),
    "settings disk full": ("full_settings; purge; kept $DATA/PG_VERSION; rm $CONF/full; purge; gone $DATA", [False, True]),
    "settings disk full, then a copy above": ("failed; full_settings; copy_above; purge; kept $DATA/PG_VERSION", [False, False]),
    "other version and a photo, first purge": ("echo 14 > $DATA/PG_VERSION; photo $DATA; purge; kept $DATA/photo $DATA/PG_VERSION", [False]),
    "folder moved away after a cut": ("cut before-drop; mv $DATA $AT/away; not_found; mv $AT/away $DATA; purge; gone $DATA",
                                      [False, False, True]),
    "folder moved and settings changed": ("failed; mv $DATA $AT/new; echo \"data_directory = '$AT/new'\" > $CONF/postgresql.conf; purge;"
                                          " gone $AT/new", [False, True]),
    "cut before the drop": ("cut before-drop; purge; gone $DATA", [False, True]),
    "cut after the data went": ("cut data-gone; purge; gone $DATA $CONF", [False, True]),
    "commands missing at the second purge": ("failed; mv $BIN/pg_dropcluster $AT.cmd; PATH=$TOOLS purge; kept $DATA/PG_VERSION;"
                                             " mv $AT.cmd $BIN/pg_dropcluster; purge; gone $DATA", [False, False, True]),
    "purge twice": ("APT_EXIT=100 purge; purge; gone $DATA", [True, True]),
    "overlay, failed, then again": ("failed; mkdir $AT.up $AT.work $AT.low; mount -t overlay o -o lowerdir=$AT.low,upperdir=$AT.up,"
                                    "workdir=$AT.work $AT; database $DATA; purge; umount $AT; purge", [False, False, True]),
    "bind mount above": ("failed; photo $AT.2/pg; mount --bind $AT.2 $AT; purge; kept $DATA/photo; umount $AT; kept $DATA/PG_VERSION",
                         [False, False]),
    "bind mount at the folder": ("failed; photo $AT.2; mount --bind $AT.2 $DATA; purge; kept $DATA/photo", [False, False]),
    # a copy
    "copy on a disk above": ("failed; tmpfs $AT.2; cp -a $DATA $AT.2; mount --bind $AT.2 $AT; purge; kept $DATA/PG_VERSION; umount $AT;"
                             " kept $DATA/PG_VERSION", [False, False]),
    "copy on a disk at the folder": ("failed; tmpfs $AT.2; cp -a $DATA/. $AT.2; mount --bind $AT.2 $DATA; purge; kept $DATA/PG_VERSION",
                                     [False, False]),
    "copy in place of the folder": ("failed; cp -a $DATA $AT/copy; mv $DATA $AT/first; mv $AT/copy $DATA; purge;"
                                    " kept $DATA/PG_VERSION $AT/first/PG_VERSION", [False, False]),
    "folder made again": ("failed; no_data; photo $DATA; purge; kept $DATA/photo", [False, False]),
    "other cluster in the folder": ("failed; database $DATA BBBBBBBB; purge; kept $DATA/PG_VERSION", [False, False]),
    "snapshot with older times": ("failed; sed -i 's/^data_changed=.*/data_changed=99999999999/' $MARK; purge; kept $DATA/PG_VERSION",
                                  [False, False]),
    # a disk inside the data folder, also in the first purge
    "disk inside, first purge": ('tmpfs "$DATA/a sub"; photo "$DATA/a sub"; purge; kept "$DATA/a sub/photo" $DATA/PG_VERSION;'
                                 ' umount "$DATA/a sub"; purge; gone $DATA', [False, False]),
    "disk inside, later purge": ("failed; tmpfs $DATA/sub; photo $DATA/sub; purge; kept $DATA/sub/photo $DATA/PG_VERSION", [False, False]),
}
# The same with real file systems on image files. They need root and the mkfs commands.
IMAGE_CASES = {
    f"{kind} {name}": (f"no_data; image {kind} $AT.img {size}; attach $AT.img $AT; database $DATA; " + steps, says)
    for kind, size in (("ext4", "64M"), ("xfs", "320M"), ("btrfs", "128M"))
    for name, (steps, says) in {
        # the first loop device stays in use, so the disk comes back with another device number
        "again after a restart": ("failed; losetup -f $AT.img; detach $AT; attach $AT.img $AT; purge; gone $DATA", [False, True]),
        "half deleted after a restart": ("HALF=1 purge; detach $AT; attach $AT.img $AT; purge; gone $DATA", [False, True]),
        "other disk": (f"failed; detach $AT; image {kind} $AT.img2 {size}; attach $AT.img2 $AT; photo $DATA; purge; kept $DATA/photo",
                       [False, False]),
        "copy of the whole disk": ("failed; detach $AT; cp $AT.img $AT.img2; attach $AT.img2 $AT; purge; kept $DATA/PG_VERSION",
                                   [False, False]),
        "snapshot put back": ("detach $AT; cp $AT.img $AT.old; attach $AT.img $AT; sleep 1.1; touch $DATA/x; failed; detach $AT;"
                              " cat $AT.old > $AT.img; attach $AT.img $AT; purge; kept $DATA/PG_VERSION", [False, False]),
        "own disk, again": ("umount $AT; no_disk_folder; attach $AT.img $DATA; mv $DATA/pg/* $DATA; rmdir $DATA/pg; failed; detach $DATA;"
                            " attach $AT.img $DATA; purge; gone $DATA/PG_VERSION", [False, True]),
        "own disk, emptied and used again": ("umount $AT; no_disk_folder; attach $AT.img $DATA; mv $DATA/pg/* $DATA; rmdir $DATA/pg; failed;"
                                             " no_files; photo $DATA; purge; kept $DATA/photo", [False, False]),
        "cut after the data went": ("cut data-gone; purge; gone $DATA", [False, True]),
        "copy in a folder made again": ("failed; cp -a $DATA $AT/copy; no_data; mkdir $DATA; cp -a $AT/copy/. $DATA; purge;"
                                        " kept $DATA/PG_VERSION", [False, False]),
    }.items()
} | {
    "btrfs read-only snapshot over the folder": (
        "no_data; image btrfs $AT.img 128M; attach $AT.img $AT; btrfs -q subvolume create $DATA; database $DATA; failed;"
        " btrfs -q subvolume snapshot -r $DATA $AT/ro; mount --bind $AT/ro $DATA; purge; kept $DATA/PG_VERSION; umount $DATA; purge;"
        " gone $DATA/PG_VERSION", [False, False, True]),
    "btrfs snapshot of the subvolume": (
        "no_data; image btrfs $AT.img 128M; attach $AT.img $AT; btrfs -q subvolume create $DATA; database $DATA; failed;"
        " btrfs -q subvolume snapshot $DATA $AT/copy; mv $DATA $AT/first; mv $AT/copy $DATA; purge;"
        " kept $DATA/PG_VERSION $AT/first/PG_VERSION", [False, False]),
    "btrfs same subvolume": (
        "no_data; image btrfs $AT.img 128M; attach $AT.img $AT; btrfs -q subvolume create $DATA; database $DATA; failed;"
        " detach $AT; attach $AT.img $AT; purge; gone $DATA/PG_VERSION", [False, True]),
}
IN_A_NAMESPACE = ["unshare", "--mount", "--propagation", "private"]     # a private mount table, gone with the process


# Limits that are known: no mark tells these apart from the folder that the first purge saw.
LIMIT_CASES = {
    "disk mounted between the check and the drop": (
        "BEFORE_DROP='mount -t tmpfs disk \"$AT\"; mkdir \"$DATA\"; touch \"$DATA/photo\"' purge; kept $DATA/photo", [False]),
    "block copy on a disk without a number": (
        "no_data; image ext4 $AT.img 64M; cp $AT.img $AT.img2; A=$(losetup --show -f $AT.img);"
        " trap 'umount $AT; dmsetup remove swt$$; losetup -d $A; losetup -d ${B:-$A}' EXIT; line='0 131072 linear';"
        " dmsetup create swt$$ --table \"$line $A 0\"; mount /dev/mapper/swt$$ $AT; database $DATA; failed; umount $AT;"
        " dmsetup remove swt$$; cp $AT.img $AT.img2; B=$(losetup --show -f $AT.img2); dmsetup create swt$$ --table \"$line $B 0\";"
        " mount /dev/mapper/swt$$ $AT; purge; kept $DATA/PG_VERSION", [False, False]),
}


def run_disk_case(machine: Machine, steps: str, says: list[bool], namespace: list[str]) -> None:
    (machine.tmp / "bin/mountpoint").unlink()                           # the real command
    at = machine.tmp / "srv"
    folder = machine.add("16/spoolwarden", data=at / "pg")
    (at / "pg/base").mkdir()
    (at / "pg/base/rest").write_text("rows\n")
    (machine.tmp / "purge.sh").write_text(machine.script(), encoding="utf-8")
    done = subprocess.run([*namespace, "bash", "-euc", DISK_TOOLS + steps], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          env={**machine.env, "AT": str(at), "DATA": str(at / "pg"), "MARK": str(folder / MARKER), "CONF": str(folder),
                               "PURGE": str(machine.tmp / "purge.sh"), "BIN": str(machine.tmp / "bin"),
                               "TOOLS": without(machine, "pg_dropcluster")})
    assert done.returncode == 0, (done.stdout, done.stderr)
    ends = [(part.strip().splitlines() or [""])[-1] for part in done.stdout.split("==\n")[:-1]]
    assert ["including all data" in end for end in ends] == says, (done.stdout, done.stderr)


@pytest.mark.parametrize("case", DISK_CASES)
def test_a_later_purge_deletes_only_the_folder_that_the_first_one_saw(machine, case):
    namespace = IN_A_NAMESPACE if os.geteuid() == 0 else [*IN_A_NAMESPACE, "--user", "--map-root-user"]
    if subprocess.run([*namespace, "true"], capture_output=True).returncode:
        pytest.skip("this system allows no private mounts")
    run_disk_case(machine, *DISK_CASES[case], namespace)


@pytest.fixture
def loop_devices(tmp_path):
    """Frees the loop devices of this test's own image files, also after a failure."""
    yield
    for line in subprocess.run(["losetup", "-nO", "NAME,BACK-FILE", "--raw"], capture_output=True, text=True).stdout.splitlines():
        name, _, file = line.partition(" ")
        if file.startswith(f"{tmp_path}/"):
            subprocess.run(["losetup", "-d", name], check=True)


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() != 0, reason="image files can only be mounted as root")
@pytest.mark.parametrize("case", IMAGE_CASES)
def test_the_same_with_real_file_systems(machine, loop_devices, case):
    if not shutil.which(f"mkfs.{case.split()[0]}"):
        pytest.skip("the mkfs command is missing")
    run_disk_case(machine, *IMAGE_CASES[case], IN_A_NAMESPACE)


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() != 0, reason="these mounts need root")
@pytest.mark.parametrize("case", LIMIT_CASES)
@pytest.mark.xfail(strict=True, reason="a known limit, named in docs/enterprise.md")
def test_known_limits(machine, loop_devices, case):
    run_disk_case(machine, *LIMIT_CASES[case], IN_A_NAMESPACE)


def test_a_hub_cluster_without_a_record_is_not_called_removed(machine):
    """What `db upgrade` of an earlier release leaves: the new cluster has Spoolwarden's name and no marker."""
    machine.add("16/spoolwarden")
    machine.add("18/spoolwarden", own=False)
    out = machine.run()
    assert "including all data" not in out
    assert "PostgreSQL cluster 18/spoolwarden is still there" in out.splitlines()[-1]
    assert (machine.var / "18/spoolwarden/PG_VERSION").is_file()
    assert not any(c.startswith("apt") for c in machine.calls())        # removing them would take its server away
