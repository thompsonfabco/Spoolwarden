"""Run by test_w01_t07_3_settings.py as root of its own user and mount namespace (`unshare --map-root-user --map-auto
--mount`), so a Hub's accounts are real: an export, then the guide's copy command into a new Hub's folders, then the
server step of `modules apply`, then what each account can read. Prints one JSON object.
argv: the source Hub's mode record, the database, the working folder."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import psycopg

from spoolwarden import apply, config, datastore_mode as dm, hostlayout
from spoolwarden.enterprise.store import reverse_export as rx
from spoolwarden.import_adapters import core

from inventory_access_driver import reachable

GUIDE = Path(__file__).resolve().parents[2] / "docs" / "enterprise.md"     # the guide with the copy command
INVENTORY = hostlayout.INVENTORY_USER    # the inventory service's account
IDS = {config.KIT_USER: 998, config.WEB_USER: 997, INVENTORY: 999, "other": 996}   # account -> uid and gid
PASSWD = "root:x:0:0::/root:/bin/sh\n" + "".join(
    f"{n}:x:{i}:{i}::/nonexistent:/usr/sbin/nologin\n" for n, i in IDS.items())     # the namespace's accounts
GROUPS = "root:x:0:\n" + "".join(f"{n}:x:{i}:\n" for n, i in IDS.items())          # and their groups
TARGETS = {f"/etc/{config.KIT_USER}/": "etc", f"/var/lib/{config.KIT_USER}/": "state",
           f"/var/lib/{config.WEB_USER}/": "web", f"/var/lib/{INVENTORY}/": "inventory",
           f"/var/backups/{config.KIT_USER}/": "backups"}       # the guide's folders -> the test's


def accounts(work: Path) -> None:
    for name, text in (("passwd", PASSWD), ("group", GROUPS)):
        (work / name).write_text(text)
        subprocess.run(["mount", "--bind", str(work / name), f"/etc/{name}"], check=True)


def guide_command(exported: Path, hub: Path) -> str:
    """The guide's one copy command, pointed at the test's folders."""
    line, = [x for x in GUIDE.read_text(encoding="utf-8").splitlines() if x.startswith("sudo sh -c ")]
    command = line.removeprefix("sudo ").replace("cd DIR ", f"cd {exported} ")
    for real, name in TARGETS.items():
        assert real in command, real
        command = command.replace(real, f"{hub / name}/")
    return command


def server_step(work: Path, hub: Path) -> None:
    for name, variable in (("etc", "ETC"), ("state", "STATE"), ("web", "WEB_STATE"), ("backups", "BACKUPS")):
        os.environ[f"SPOOLWARDEN_{variable}"] = str(hub / name)
    os.environ.update(SPOOLWARDEN_NO_SYSTEMD="1", SPOOLWARDEN_OPT=str(work / "opt"),
                      SPOOLWARDEN_SETUP_RUN=str(work / "run"))
    dm.record_path = lambda: work / "new-record" / dm.RECORD_NAME     # the new Hub has never been converted
    (work / "new-record").mkdir()
    with dm.record_lock():                             # as the install's boot check leaves a new Hub
        dm.forget_cache()
        dm.write_record(dm.transition(dm.read_mode().record, dm.HOME))
    apply.write_hub_dropin = apply.write_avahi = lambda ex, port: None      # the machine's unit and advert files
    apply.execute([apply.Action("server_setup", "")], run=lambda command: None)


def as_account(uid: int, hub: Path) -> dict:
    """The files below `hub` that the account reads, and whether it can write in the state folder."""
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.close(read)
            os.setgroups([])
            os.setgid(uid)
            os.setuid(uid)
            found = []
            for folder, _folders, files in os.walk(hub):
                for name in files:
                    try:
                        with open(os.path.join(folder, name), "rb") as handle:
                            handle.read(1)
                        found.append(Path(folder, name).relative_to(hub).as_posix())
                    except OSError:
                        pass
            with os.fdopen(write, "w") as out:
                json.dump({"read": found, "writes_state": os.access(hub / "state", os.W_OK)}, out)
            code = 0
        finally:
            os._exit(code)
    os.close(write)
    with os.fdopen(read) as result:
        text = result.read()
    assert os.waitpid(pid, 0)[1] == 0, "the probe failed"
    return json.loads(text)


def main(record: str, conninfo: str, work: str) -> None:
    folder, hub = Path(work), Path(work) / "new"
    accounts(folder)
    dm.record_path = lambda: Path(record)
    live = core.Source(*(folder / "live" / name for name in rx.ROOTS))

    def backup(into: Path) -> Path:      # stands for the verified backup, which its own test covers
        (into / "backup.zip.enc").write_bytes(b"backup")
        return into / "backup.zip.enc"

    try:
        with psycopg.connect(conninfo, autocommit=True) as connection:
            report = rx.export(folder / "out", connection, live, backup=backup, private=folder / "export.key",
                               public=folder / "trust" / "export.pub", owner=os.stat("/").st_uid, say=lambda text: None)
        _copy_and_look(folder, hub, report)
    finally:                    # give the test's account its folders back: it could not remove them otherwise
        subprocess.run(["chown", "-R", "0:0", str(folder)], check=False)


def _copy_and_look(folder: Path, hub: Path, report: dict) -> None:
    for name in ("etc", "state", "inventory", "backups"):   # as an installation leaves them, but for owners and modes
        (hub / name).mkdir(parents=True)
    hub.chmod(0o755)
    subprocess.run(guide_command(folder / "out", hub), shell=True, check=True)
    server_step(folder, hub)
    reachable(hub / "etc")
    exported = sorted(p.relative_to(folder / "out").as_posix() for name in rx.ROOTS
                      for p in (folder / "out" / name).rglob("*") if p.is_file())
    print("RESULT " + json.dumps({
        "exported": exported, "left_out": report["settings_left_out"],
        "accounts": {name: as_account(uid, hub) for name, uid in IDS.items()},
        "folders": {name: [(hub / name).stat().st_uid, (hub / name).stat().st_gid,
                           (hub / name).stat().st_mode & 0o7777] for name in rx.ROOTS}}))


if __name__ == "__main__":
    main(*sys.argv[1:])
