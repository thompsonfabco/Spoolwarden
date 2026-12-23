"""Run by test_w01_inventory_access.py as root of its own user and mount namespace (`unshare --map-root-user --map-auto
--mount`), so the Hub's accounts are real: they are in /etc/passwd there, root can give files to their groups, and a
forked child can become the inventory service's user. Prints one JSON object. argv: the case, the working folder."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from spoolwarden import apply, config, datastore_mode, inventory_access, inventory_api_clients
from spoolwarden.enterprise.store import conninfo, pool
from spoolwarden.hostlayout import HUB_GROUP
from spoolwarden.inventory_backends import NATIVE_UNIT

UID = GID = 999       # the inventory service's account in the namespace
KIT = 998             # the Hub's group there
PASSWD = (f"root:x:0:0::/root:/bin/sh\n{HUB_GROUP}:x:998:998::/nonexistent:/usr/sbin/nologin\n"
          "spoolwarden-inventory:x:999:999::/nonexistent:/usr/sbin/nologin\n"
          f"{config.WEB_USER}:x:997:997::/nonexistent:/usr/sbin/nologin\n")    # the namespace's accounts
GROUPS = (f"root:x:0:\n{HUB_GROUP}:x:998:\nspoolwarden-inventory:x:999:\n"
          f"{config.WEB_USER}:x:997:\n")                                    # and their groups
MARKER = '<?xml version="1.0"?><restore-pending restore_id="r1" step="loaded"/>'    # a restore's own marker
# The settings folder as install and apply leave it: name -> (mode, group).
FILES = {"config.xml": (0o640, KIT), "config.json": (0o640, KIT), "key.pem": (0o640, KIT), "cert.pem": (0o644, KIT),
         "bambu_hardware.xml": (0o644, 0), "inventory-api-clients.xml": (0o644, 0), "reader-ota.pub": (0o644, 0),
         "anthropic_key": (0o640, KIT), "setup_code": (0o600, 0), "notes.d/owner.txt": (0o644, 0),
         "enterprise/database.xml": (0o640, KIT), "enterprise/master.key": (0o640, KIT),
         "enterprise/mtls_ca.pem": (0o644, KIT), "enterprise/db/password": (0o600, 0)}
# The folders below it (and itself), the same way.
FOLDERS = {"": (0o2750, KIT), "enterprise": (0o750, KIT), "enterprise/db": (0o700, 0), "notes.d": (0o755, 0)}


def accounts(base: Path) -> None:
    for name, text in (("passwd", PASSWD), ("group", GROUPS)):
        (base / name).write_text(text)
        subprocess.run(["mount", "--bind", str(base / name), f"/etc/{name}"], check=True)


def reachable(path: Path) -> None:
    """Let the other account walk the test's own temporary folders down to `path` (search only)."""
    for folder in path.parents:
        st = folder.stat()
        if st.st_uid == 0 and not st.st_mode & 0o001:
            folder.chmod((st.st_mode & 0o7777) | 0o011)


def as_inventory(probe):
    """What `probe()` returns in a child that is the inventory service's user, with no other group."""
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.close(read)
            os.setgroups([])
            os.setgid(GID)
            os.setuid(UID)
            with os.fdopen(write, "w") as out:
                json.dump(probe(), out)
            code = 0
        except BaseException:
            import traceback
            traceback.print_exc()
        finally:
            os._exit(code)
    os.close(write)
    with os.fdopen(read) as result:
        text = result.read()
    if os.waitpid(pid, 0)[1]:
        raise SystemExit("the probe as the inventory user failed")
    return json.loads(text)


def make_settings(etc: Path) -> None:
    """The settings folder made anew, as a first install or a restore's swap leaves it: no ACL entries."""
    subprocess.run(["install", "-d", "-m", "2750", "-o", "root", "-g", HUB_GROUP, str(etc)], check=True)
    for name, (mode, group) in FOLDERS.items():
        (etc / name).mkdir(exist_ok=True)
        os.chown(etc / name, 0, group)
        os.chmod(etc / name, mode)
    for name, (mode, group) in FILES.items():
        path = etc / name
        path.write_text(f"content of {name}")
        os.chown(path, 0, group)
        os.chmod(path, mode)


def own_record(base: Path) -> None:
    """A mode record of this case's own, holding ENTERPRISE_PG before any settings exist."""
    path = base / "authority" / datastore_mode.RECORD_NAME
    datastore_mode.record_path = lambda: path
    path.parent.mkdir()
    record(datastore_mode.ENTERPRISE_PG)


def record(mode: str) -> None:
    """Write the mode record through the product's writer."""
    fields = ({"cutover_id": "c" * 32, "system_identifier": "7", "database_name": "spoolwarden"}
              if mode == datastore_mode.ENTERPRISE_PG else {"earlier_mode": datastore_mode.LEGACY_SPLIT}
              if mode == datastore_mode.MIGRATING else {})
    with datastore_mode.record_lock():
        datastore_mode.forget_cache()
        datastore_mode.write_record(datastore_mode.transition(datastore_mode.read_mode().record, mode, **fields))


def run(kind: str) -> None:
    """The apply step of that kind on the native inventory's unit, through the product's own executor."""
    apply.execute([apply.Action(kind, NATIVE_UNIT)], run=lambda command: None)


def reach(etc: Path) -> dict:
    """What the inventory user can list, read and look up below `etc`, by the names root knows."""
    names = sorted(str(p.relative_to(etc)) for p in etc.rglob("*"))

    def probe():
        listed, read, seen = [], [], []
        for name in ["", *names]:
            path = etc / name
            try:
                os.lstat(path)
                seen.append(name)
            except OSError:
                pass
            try:
                if os.path.isdir(path):
                    os.listdir(path)
                    listed.append(name)
                else:
                    with open(path, "rb") as handle:
                        handle.read(1)
                    read.append(name)
            except OSError:
                pass
        return {"listed": listed, "read": read, "seen": seen}

    return as_inventory(probe)


def entries(etc: Path) -> dict:
    """name -> the permission the inventory user's own ACL entry gives, where there is one."""
    from spoolwarden import acl
    found = {}
    for path in [etc, *etc.rglob("*")]:
        perm = acl.users_of(path).get(UID)
        if perm is not None:
            found["" if path == etc else str(path.relative_to(etc))] = perm
    return found


def marker_state(etc: Path):
    """What the inventory user's own marker check says: None (no restore), or [restore_id, step]."""
    marker = etc / "enterprise" / "restore-pending.xml"
    conninfo.read_restore_pending_file(marker)     # loads what it imports before a child drops its rights

    def probe():
        os.environ["SPOOLWARDEN_ETC"] = str(etc)
        found = conninfo.read_restore_pending_file(marker)
        try:
            pool.check_restore_pending_file(marker)
            stopped = False
        except pool.RestorePendingError:
            stopped = True
        assert stopped == (found is not None)
        return None if found is None else list(found)

    return as_inventory(probe)


def markers(etc: Path) -> dict:
    """The marker check with no marker, the restore's own, a damaged one, a link and a dangling link."""
    marker = etc / "enterprise" / "restore-pending.xml"
    out = {"absent": marker_state(etc)}
    for name, text in (("present", MARKER), ("damaged", "<restore-pending")):
        marker.write_text(text)
        os.chown(marker, 0, KIT)
        marker.chmod(0o640)
        out[name] = marker_state(etc)
        marker.unlink()
    for name, target in (("linked", etc / "cert.pem"), ("dangling", etc / "nothing")):
        marker.symlink_to(target)
        out[name] = marker_state(etc)
        marker.unlink()
    return out


def access(base: Path) -> dict:
    etc = base / "etc"
    os.environ["SPOOLWARDEN_ETC"] = str(etc)
    own_record(base)
    make_settings(etc)
    reachable(etc)
    out = {"before": reach(etc), "markers_before": marker_state(etc), "modes_before": modes(etc)}
    run("enable")                                   # a first install's apply
    out.update(installed=reach(etc), entries=entries(etc), markers=markers(etc), modes=modes(etc))
    run("enable")                                   # the same apply again
    out["twice"] = entries(etc)
    subprocess.run(["install", "-d", "-m", "2750", "-o", "root", "-g", HUB_GROUP, str(etc)], check=True)
    out["after_install_d"] = entries(etc)           # an update: install.sh sets the folder's rights, then applies
    run("enable")
    out["updated"] = entries(etc)
    etc.rename(base / "replaced")                   # a restore swaps new folders in, then applies
    make_settings(etc)
    out["swapped"] = marker_state(etc)
    run("enable")
    out.update(restored=entries(etc), restored_marker=marker_state(etc))
    clients = inventory_api_clients.ClientList(
        "192.0.2.1", (inventory_api_clients.Client("192.0.2.2", "kept-out", inventory_api_clients.READ),))
    held = datastore_mode.record_path()             # the list is a file only on a Hub in a file mode: a HOME record of
    other = base / "home-record.xml"                # its own, so the entries given above stay
    with datastore_mode.record_lock():
        datastore_mode.write_record(datastore_mode.transition(None, datastore_mode.HOME), other)
    datastore_mode.record_path = lambda: other
    datastore_mode.forget_cache()
    inventory_api_clients.save(clients, etc / "inventory-api-clients.xml")   # written while the search is granted
    datastore_mode.record_path = lambda: held
    datastore_mode.forget_cache()
    out["saved"] = reach(etc)
    os.chmod(etc / "cert.pem", 0o640)               # closed by its mode since the grant: its entry goes too
    run("disable")                                  # the native inventory removed
    out.update(removed=entries(etc), removed_reach=reach(etc), removed_marker=marker_state(etc))
    root, resources = base / "root", base / "resources"   # a migration's run installs the unit and starts it itself
    nested = root / str(etc).lstrip("/")
    nested.parent.mkdir(parents=True)
    make_settings(nested)
    (resources / "systemd").mkdir(parents=True)
    (resources / "systemd" / NATIVE_UNIT).write_text("[Unit]\n")
    under = root / str(datastore_mode.record_path()).lstrip("/")
    under.parent.mkdir(parents=True)
    under.write_bytes(datastore_mode.record_path().read_bytes())
    apply.execute([apply.Action("install_unit", NATIVE_UNIT)], run=lambda command: None, resources=resources, root=root)
    out["unit_installed"] = entries(nested)
    return out


def each_mode(base: Path) -> dict:
    """Every mode and every change of it through the product's own writers: what the account can ask about after the
    write alone, and again after apply's two steps on its unit."""
    etc = base / "etc"
    os.environ["SPOOLWARDEN_ETC"] = str(etc)
    path = base / "authority" / datastore_mode.RECORD_NAME
    datastore_mode.record_path = lambda: path
    path.parent.mkdir()
    make_settings(etc)
    reachable(etc)

    def state() -> list:
        return [marker_state(etc) is None, entries(etc).get("")]     # can it tell there is no marker; its entry

    out = {}

    def step(name: str, change) -> None:
        change()
        written = state()
        run("enable")
        out[name] = [written, state()]

    step("home", lambda: record(datastore_mode.HOME))
    step("split", lambda: record(datastore_mode.LEGACY_SPLIT))
    with datastore_mode.transition_lock() as lock:
        step("migrating", lambda: datastore_mode.enter_migrating(lock))
        step("left", lambda: datastore_mode.leave_migrating(lock))
        step("again", lambda: datastore_mode.enter_migrating(lock))
    step("database", lambda: record(datastore_mode.ENTERPRISE_PG))
    step("recovery", lambda: record(datastore_mode.RECOVERY_REQUIRED))
    step("rebound", lambda: record(datastore_mode.ENTERPRISE_PG))
    run("disable")
    out["unit_off"] = [state(), entries(etc)]
    run("enable")
    (etc / "enterprise" / "database.xml").unlink()      # Enterprise removed: what is left of its record is a leftover
    step("cleared", lambda: datastore_mode.clear_leftover())
    return out


WEB = 997                                       # the web unit's account in the namespace
TIGHTENED = {"cert.pem": 0o600, "enterprise": 0o700, "bambu_hardware.xml": 0o600}    # the owner's own chmods


def effective(path: Path) -> dict:
    """What every entry of `path` but the inventory user's may do, the mask applied."""
    from spoolwarden import acl
    held = acl._read(path, acl.ACCESS)
    if held is None:
        mode = path.stat().st_mode
        return {"owner": mode >> 6 & 7, "group": mode >> 3 & 7, "other": mode & 7}
    mask = next((perm for tag, perm, _ in held if tag == acl.MASK), 7)
    names = {acl.USER_OBJ: "owner", acl.GROUP_OBJ: "group", acl.OTHER: "other"}
    found = {}
    for tag, perm, eid in held:
        if tag == acl.USER and eid != UID:
            found[f"user {eid}"] = perm & mask
        elif tag in names:
            found[names[tag]] = perm & mask if tag == acl.GROUP_OBJ else perm
    return found


def as_web(path: Path) -> list:
    """Whether the web unit's user can read and write `path`."""
    pid = os.fork()
    if pid == 0:
        os.setgroups([])
        os.setgid(WEB)
        os.setuid(WEB)
        os._exit(os.access(path, os.R_OK) + 2 * os.access(path, os.W_OK))
    code = os.waitpid(pid, 0)[1] >> 8
    return [bool(code & 1), bool(code & 2)]


def tightened(base: Path) -> dict:
    """The owner's chmod on three paths that hold entries, then the account's entries taken back and given again, in
    the order INVENTORY_ACCESS_FIRST names first."""
    from spoolwarden import acl
    etc = base / "etc"
    os.environ["SPOOLWARDEN_ETC"] = str(etc)
    own_record(base)
    make_settings(etc)
    reachable(etc)
    run("enable")
    acl.grant(etc / "bambu_hardware.xml", {WEB: acl.R | acl.W})
    for name, mode in TIGHTENED.items():
        os.chmod(etc / name, mode)

    def state() -> dict:
        return {"modes": {n: (etc / n).stat().st_mode & 0o7777 for n in TIGHTENED},
                "others": {n: effective(etc / n) for n in TIGHTENED},
                "web": as_web(etc / "bambu_hardware.xml"), "tells": marker_state(etc) is None}

    out = {"before": state()}
    steps = [("revoke", "disable"), ("grant", "enable")]
    if os.environ["INVENTORY_ACCESS_FIRST"] == "grant":
        steps.reverse()
    for name, kind in steps:
        run(kind)
        out[name] = state()
    os.chmod(etc / "enterprise", 0o750)             # the owner opens the folder again
    run("enable")
    out["opened"] = marker_state(etc) is None
    return out


def read_only(base: Path) -> dict:
    """The record written again over settings on a read-only mount, as the backup unit sees them: what is printed."""
    import contextlib
    import io

    from spoolwarden import acl
    etc = base / "etc"
    os.environ["SPOOLWARDEN_ETC"] = str(etc)
    own_record(base)
    make_settings(etc)
    reachable(etc)
    run("enable")

    def mount(*how: str) -> None:
        subprocess.run(["mount", *how, str(etc)], check=True)

    def written() -> str:
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            record(datastore_mode.ENTERPRISE_PG)
        return said.getvalue()

    mount("--bind", str(etc))
    mount("-o", "remount,bind,ro")
    out = {"right": written()}
    mount("-o", "remount,bind,rw")
    acl.revoke(etc / "enterprise", {UID})
    mount("-o", "remount,bind,ro")
    out["missing"] = written()
    subprocess.run(["umount", str(etc)], check=True)
    return out


# The accounts that read the settings: name -> (uid, gid). The Hub reaches root's files by its group.
ACCOUNTS = {"hub": (KIT, KIT), "web": (WEB, WEB), "inventory": (UID, GID)}
# The paths the owner shuts: name -> (the shut mode, the usual mode). "s:" is below the state folder.
SHUT = {"": (0o700, 0o2750), "enterprise": (0o700, 0o750), "config.json": (0o600, 0o640),
        "anthropic_key": (0o600, 0o640), "enterprise/database.xml": (0o600, 0o640),
        "s:profiles": (0o700, 0o750), "s:profiles/build.lock": (0o600, 0o644)}
PROBED = [*SHUT, "cert.pem", "s:", "s:profiles/stored.json"]      # what every account is asked about


def where(base: Path, name: str) -> Path:
    return base / "state" / name[2:] if name.startswith("s:") else base / "etc" / name


def rights(base: Path, names=PROBED, accounts=ACCOUNTS) -> dict:
    """Account -> path -> what it can do there (R_OK | W_OK | X_OK, as the kernel answers it)."""
    paths = {name: where(base, name) for name in names}
    out = {}
    for account, (uid, gid) in accounts.items():
        read, write = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
            found = {n: sum(bit for bit in (os.R_OK, os.W_OK, os.X_OK) if os.access(p, bit))
                     for n, p in paths.items()}
            os.write(write, json.dumps(found).encode())
            os._exit(0)
        os.close(write)
        with os.fdopen(read) as result:
            out[account] = json.loads(result.read())
        os.waitpid(pid, 0)
    return out


def settings_and_state(base: Path) -> None:
    """Both folders made anew, without an ACL entry."""
    for name in ("etc", "state"):
        shutil.rmtree(base / name, ignore_errors=True)
    os.environ["SPOOLWARDEN_ETC"] = str(base / "etc")
    os.environ["SPOOLWARDEN_STATE"] = str(base / "state")
    make_settings(base / "etc")
    state = base / "state"
    (state / "profiles").mkdir(parents=True)
    (state / "profiles" / "stored.json").write_text("{}")
    (state / "profiles" / "build.lock").write_text("")
    for path, mode in ((state, 0o750), (state / "profiles", 0o750), (state / "profiles" / "stored.json", 0o644),
                       (state / "profiles" / "build.lock", 0o644)):
        os.chown(path, KIT, KIT)
        os.chmod(path, mode)
    reachable(base / "etc")


def callers(base: Path) -> dict:
    """Every caller that gives an entry, by name."""
    from spoolwarden import config, web_access
    etc = base / "etc"

    def web_read() -> None:
        for name in ("config.json", "anthropic_key"):
            config.grant_web_read(etc / name)

    def shield() -> None:
        for name in ("config.json", "cert.pem"):
            inventory_access.shield(etc / name)

    return {"web": lambda: web_access.grant(WEB, KIT), "web_read": web_read,
            "inventory": lambda: inventory_access.grant(etc), "shield": shield,
            "revoke": lambda: inventory_access.revoke(etc)}


def apply_all(base: Path) -> None:
    for name in ("web", "web_read", "inventory"):
        callers(base)[name]()


def mode_of(path: Path) -> int:
    return path.stat().st_mode & 0o7777


def chmod_back(base: Path) -> dict:
    """For every shut path and caller: chmod shut, grant once or three times, chmod back; with entries there from an
    apply and with the path shut before its first entry."""
    own_record(base)
    settings_and_state(base)
    apply_all(base)
    out = {"healthy": rights(base), "rows": {}}
    for name, (shut, usual) in SHUT.items():
        for caller in callers(base):
            for times in (1, 3):
                for entered in (True, False):
                    settings_and_state(base)
                    if entered:
                        apply_all(base)
                    path = where(base, name)
                    row = {"before": rights(base)}
                    os.chmod(path, shut)
                    row["shut_modes"] = [mode_of(where(base, n)) for n in SHUT]
                    for _ in range(times):
                        callers(base)[caller]()
                    row["granted_modes"] = [mode_of(where(base, n)) for n in SHUT]
                    os.chmod(path, usual)
                    row["after"] = rights(base)
                    if caller == "revoke":          # what was taken stays taken until the next apply
                        row["before"]["inventory"] = row["after"]["inventory"]
                    apply_all(base)
                    row["applied"] = rights(base)
                    row["differs"] = {who: {n: [v, row["after"][who][n]] for n, v in seen.items()
                                            if row["after"][who][n] != v} for who, seen in row["before"].items()}
                    out["rows"][f"{name or 'etc'} {caller} x{times} {'entered' if entered else 'first'}"] = row
    return out


# The paths the owner shuts only partly: name -> (the shut modes, the usual mode).
PARTLY = {"": ((0o2710, 0o710), 0o2750), "enterprise": ((0o2710, 0o710), 0o750), "cert.pem": ((0o604,), 0o644),
          "cert.pem.bak": ((0o604,), 0o644), "enterprise/mtls_ca.pem": ((0o604,), 0o644)}


def partly_shut(base: Path) -> dict:
    """Each path partly shut before its first entry, one grant, the usual mode back."""
    own_record(base)
    everyone = {**ACCOUNTS, "stranger": (996, 996)}    # and an account in no group of the product
    rows = {}
    for name, (shuts, usual) in PARTLY.items():
        for shut in shuts:
            for caller in ("web", "inventory"):
                settings_and_state(base)
                bak = base / "etc" / "cert.pem.bak"
                bak.write_text("x")
                os.chown(bak, 0, KIT)
                bak.chmod(0o644)
                path = where(base, name)
                row = {"before": rights(base, PARTLY, everyone)}
                os.chmod(path, shut)
                row["shut"] = rights(base, PARTLY, everyone)
                callers(base)[caller]()
                row["granted"] = rights(base, PARTLY, everyone)
                row["mode"] = [shut, mode_of(path)]
                os.chmod(path, usual)
                row["after"] = rights(base, PARTLY, everyone)
                rows[f"{name or 'etc'} {shut:o} {caller}"] = row
    return rows


def new_files(base: Path) -> dict:
    """Files the product writes after the grants, next to files that were there."""
    from spoolwarden import config, pairing
    own_record(base)
    settings_and_state(base)
    apply_all(base)
    old = rights(base)
    for name in ("config.json", "anthropic_key"):
        where(base, name).unlink()
        config._write(where(base, name), lambda fh: fh.write(b"{}"))
    stored = where(base, "s:profiles/stored.json")
    stored.unlink()
    pairing._write_atomic(stored, b"{}", 0o644, state_owned=True)
    return {"old": old, "new": rights(base)}


def said(work) -> str:
    import contextlib
    import io
    text = io.StringIO()
    with contextlib.redirect_stdout(text):
        work()
    return text.getvalue()


def group_entry(path: Path) -> int:
    from spoolwarden import acl
    return next(perm for tag, perm, _ in acl._read(path, acl.ACCESS) if tag == acl.GROUP_OBJ)


def short_group(base: Path) -> dict:
    """A folder whose group entry is short (as an earlier grant left it), shut and then opened by the owner."""
    from spoolwarden import acl
    own_record(base)
    settings_and_state(base)
    folder = base / "etc" / "enterprise"
    os.setxattr(folder, acl.ACCESS, acl.encode([
        (acl.USER_OBJ, 7, acl.UNDEFINED), (acl.USER, 1, UID), (acl.GROUP_OBJ, 0, acl.UNDEFINED),
        (acl.MASK, 0, acl.UNDEFINED), (acl.OTHER, 0, acl.UNDEFINED)]))
    grant = lambda: inventory_access.grant(base / "etc")
    state = lambda: {"mode": mode_of(folder), "group": group_entry(folder)}
    out = {"said": said(grant), "shut": state(), "said_again": said(grant), "again": state()}
    os.chmod(folder, 0o750)
    grant()
    out.update(opened=state(), hub=rights(base)["hub"]["enterprise"] == os.R_OK | os.X_OK)
    return out


def told(base: Path) -> dict:
    """A shut folder met by two grants in one day and one on the next."""
    from spoolwarden import acl
    own_record(base)
    settings_and_state(base)
    os.chmod(base / "etc", 0o700)
    grant = lambda: inventory_access.grant(base / "etc")
    out = {"first": said(grant), "second": said(grant)}
    os.setxattr(base / "etc", acl.SAID, b"2000-01-01")
    out["next_day"] = said(grant)
    out.update(_persons_day(base))
    return out


def _persons_day(base: Path) -> dict:
    """On one day: the web's grant, a person's apply, the update timer's apply and an hourly run."""
    from spoolwarden import acl, apply, modules, web_access
    from spoolwarden.cli import context
    settings_and_state(base)
    os.chmod(base / "etc" / "enterprise", 0o700)
    modules.enabled = lambda cfg: set()
    context._plan_after_migration = lambda: ({}, [])
    apply.finish = lambda cfg, **kw: None

    def work(actions, **kw) -> None:
        for _ in range(2):              # one run meets a path more than once
            inventory_access.grant(base / "etc")

    apply.execute = work
    out = {"web": said(lambda: web_access.grant(WEB, KIT)), "person": said(context._run_apply)}
    os.environ[acl.AUTOMATIC] = "1"
    out["timer"] = said(context._run_apply)
    del os.environ[acl.AUTOMATIC]
    out["hourly"] = said(lambda: inventory_access.grant(base / "etc"))
    return out


def modes(etc: Path) -> dict:
    return {str(p.relative_to(etc)): p.stat().st_mode for p in [etc, *etc.rglob("*")]}


def no_acl(base: Path) -> dict:
    """The settings on a file system that keeps no ACLs (ramfs)."""
    held = base / "held"
    held.mkdir()
    subprocess.run(["mount", "-t", "ramfs", "ramfs", str(held)], check=True)
    held.chmod(0o755)
    etc = held / "etc"
    os.environ["SPOOLWARDEN_ETC"] = str(etc)
    own_record(base)
    make_settings(etc)
    reachable(etc)
    run("enable")
    run("disable")
    inventory_access.shield(etc / "cert.pem")
    return {"reach": reach(etc), "marker": marker_state(etc)}


def ready(base: Path) -> dict:
    """The inventory service itself, as its own user, on the bound database of the calling test: /ready per state of
    the marker, before and after apply's grant."""
    from starlette.testclient import TestClient

    from spoolwarden import config, datastore_mode, native_inventory_service
    from spoolwarden.enterprise import store

    etc = config.paths().etc
    datastore_mode.seal_roots = lambda: (etc, config.paths().state)
    socket_dir = Path(os.environ["INVENTORY_ACCESS_SOCKET"])
    socket_dir.chmod(0o711)
    credentials = base / "credentials"              # what systemd's LoadCredential gives the unit
    credentials.mkdir()
    (credentials / "database.xml").write_bytes((etc / "enterprise" / "database.xml").read_bytes())
    os.chown(credentials, UID, GID)
    os.chown(credentials / "database.xml", UID, GID)
    os.environ["CREDENTIALS_DIRECTORY"] = str(credentials)
    for path, mode in ((etc, 0o2750), (etc / "enterprise", 0o750)):
        os.chown(path, 0, KIT)
        os.chmod(path, mode)
    for path in (etc / "enterprise" / "database.xml", etc / config.SPLIT_MARKER, etc / "config.json"):
        if path.exists():
            os.chown(path, 0, KIT)
            os.chmod(path, 0o640)
    held = datastore_mode.record_path()
    held.chmod(0o644)
    held.parent.chmod(0o755)
    for path in (etc, credentials, held):
        reachable(path)
    database = base / "inventory" / "inventory.db"

    def answer() -> int:
        store.reset_for_tests()
        datastore_mode.forget_cache()
        provider = native_inventory_service._backend()()
        try:
            app = native_inventory_service.create_app(database, provider=provider)
            with TestClient(app, base_url="http://localhost") as client:
                return client.get("/ready").status_code
        finally:
            provider.close()
            store.reset_for_tests()

    out = {"root": answer()}                        # also loads every module before a child drops its rights
    out["before"] = as_inventory(answer)
    # The conversion's way in: the record's writer alone, no apply. The second write is the binding the activation
    # made, as it was.
    datastore_mode.forget_cache()
    bound = datastore_mode.read_mode().record
    moving = datastore_mode.transition(bound, datastore_mode.MIGRATING, earlier_mode=datastore_mode.ENTERPRISE_PG)
    for written in (moving, bound):
        with datastore_mode.record_lock():
            datastore_mode.write_record(written)
    datastore_mode.forget_cache()
    marker = etc / "enterprise" / "restore-pending.xml"
    out["absent"] = as_inventory(answer)
    for name, text in (("present", MARKER), ("damaged", "<restore-pending")):
        marker.write_text(text)
        os.chown(marker, 0, KIT)
        marker.chmod(0o640)
        out[name] = as_inventory(answer)
        marker.unlink()
    marker.symlink_to(etc / "nothing")
    out["linked"] = as_inventory(answer)
    marker.unlink()
    out["cleared"] = as_inventory(answer)
    shutil.rmtree(credentials)                      # the other account's: the calling test cannot remove it
    return out


if __name__ == "__main__":
    case, folder = sys.argv[1], Path(sys.argv[2])
    hook = os.environ.get("INVENTORY_ACCESS_HOOK")
    if hook:
        sys.path.insert(0, hook)
        import spoolwarden_record_hook
        spoolwarden_record_hook.install()
    accounts(folder)
    result = {"access": access, "no_acl": no_acl, "ready": ready, "modes": each_mode,
              "tightened": tightened, "read_only": read_only, "chmod_back": chmod_back, "new_files": new_files,
              "short_group": short_group, "told": told,
              "partly_shut": partly_shut}[case](folder)
    shutil.rmtree(folder / "state", ignore_errors=True)    # the Hub's own: the calling test cannot remove it
    print("RESULT " + json.dumps(result))
