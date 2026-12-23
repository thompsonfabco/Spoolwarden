"""Run by test_w01_remote_ca.py as root of its own user and mount namespace, as inventory_access_driver.py is: the
Hub's accounts are real and each connects, as itself, to a PostgreSQL that speaks TLS on another address of the box.
Prints one JSON object. argv: the case, the working folder, the server's port, its CA file, another issuer's."""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import psycopg

from inventory_access_driver import KIT, UID as INVENTORY, accounts, make_settings, own_record, reachable
from spoolwarden import apply, web_access
from spoolwarden.apply import executor
from spoolwarden.enterprise.store import cluster, conninfo, server_ca
from spoolwarden.enterprise.store.errors import RoleCheckError
from spoolwarden.inventory_backends import NATIVE_UNIT

WEB = 997                      # the web unit's account in the namespace
ADDRESS = "127.0.0.2"          # the database server: another address of the box
HOST = "pg.remote.test"        # the name its certificate carries
# account -> (uid, gid, the database roles its processes connect as); the printer listener is the inventory's account
ACCOUNTS = {"hub": (KIT, KIT, ("service_r", "service_w")), "web": (WEB, WEB, ("web_r",)),
            "inventory": (INVENTORY, INVENTORY, ("inventory_r", "inventory_w")),
            "root": (0, 0, ("owner", "helper_r", "helper_w", "backup"))}


def as_account(name: str, probe):
    """What `probe()` returns in a child that is that account, with no other group."""
    uid, gid, _roles = ACCOUNTS[name]
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.close(read)
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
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
        raise SystemExit(f"the probe as {name} failed")
    return json.loads(text)


def database_xml(etc: Path, port: int, source: Path, creds: Path) -> None:
    roles = " ".join(f'{key}="{role}"' for key, role in conninfo.DEFAULT_ROLES.items())
    path = etc / "enterprise" / "database.xml"
    path.write_text(f'<enterprise-database version="1"><server mode="remote" host="{HOST}" hostaddr="{ADDRESS}" '
                    f'port="{port}" dbname="sw" sslmode="verify-full" sslrootcert="{source}" auth="cert" '
                    f'min_tls="TLSv1.3" credentials_dir="{creds}"/><roles {roles}/></enterprise-database>')
    os.chown(path, 0, KIT)
    path.chmod(0o640)


def opens(path: Path) -> dict:
    """account -> whether it can open `path`."""
    def probe():
        try:
            with open(path, "rb") as fh:
                return bool(fh.read(1))
        except OSError:
            return False

    return {name: as_account(name, probe) for name in ACCOUNTS}


def connects(cfg) -> dict:
    """account -> "ok" when every one of its roles connects with TLS, else the first failure's words."""
    def as_roles(name):
        for role in ACCOUNTS[name][2]:
            try:
                params = conninfo.build_conninfo_params(cfg, role)
                with psycopg.connect(**params) as conn:
                    if not conn.execute("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()").fetchone()[0]:
                        return "no TLS"
            except (RoleCheckError, psycopg.Error) as exc:
                return str(exc)
        return "ok"

    return {name: as_account(name, lambda n=name: as_roles(n)) for name in ACCOUNTS}


def features_apply() -> str:
    """apply's Enterprise database step through the product's executor. The database's migration stands in as one
    owner connection, made where the real one is: before the drop-ins. "ok", or what apply said."""
    def migrate(db_cfg=None, **_kw):
        try:
            psycopg.connect(**conninfo.build_conninfo_params(conninfo.load_config(), "owner")).close()
        except psycopg.Error as exc:
            raise cluster.ClusterError(f"could not connect: {exc}") from exc

    cluster.migrate_and_import_events = migrate
    executor._write_enterprise_db_dropins = lambda *a, **kw: None
    executor._regrant_web_access = lambda: web_access.grant(WEB, KIT)
    executor._ensure_service_spool_parent = executor._ensure_root_audit_spool = lambda: None
    try:
        apply.execute([apply.Action("enterprise_db", "on")], run=lambda command: None)
    except (apply.ApplyError, RoleCheckError, SystemExit) as exc:
        return str(exc)
    return "ok"


def setup(base: Path, port: int, ca: Path, *, place: str = "enterprise/db/ca.pem", mode: int = 0o600):
    etc = base / "etc"
    os.environ["SPOOLWARDEN_ETC"] = str(etc)
    own_record(base)
    make_settings(etc)
    creds = base / "creds"          # no client certificate: the server asks for none
    creds.mkdir(mode=0o755)
    source = etc / place
    shutil.copyfile(ca, source)
    os.chmod(source, mode)
    database_xml(etc, port, source, creds)
    reachable(etc)
    web_access.grant(WEB, KIT)
    apply.execute([apply.Action("enable", NATIVE_UNIT)], run=lambda command: None)   # the inventory's search
    return etc, source


def service(base: Path, port: int, ca: Path, other: Path, **where) -> dict:
    etc, source = setup(base, port, ca, **where)
    cfg = conninfo.load_config()
    copy = server_ca.path()
    out = {"named_opens": opens(source), "without_copy": connects(cfg), "applied": features_apply()}
    st = os.stat(copy)
    out.update(copy=[st.st_uid, st.st_gid, st.st_mode & 0o7777], copy_opens=opens(copy), connects=connects(cfg),
               named=[os.stat(source).st_mode & 0o7777, os.stat(source.parent).st_mode & 0o7777])
    apply.execute([apply.Action("enable", NATIVE_UNIT)], run=lambda command: None)   # the search granted again
    out["again"] = connects(cfg)
    return out


def states(base: Path, port: int, ca: Path, other: Path) -> dict:
    etc, source = setup(base, port, ca)
    cfg = conninfo.load_config()
    copy = server_ca.path()
    good = ca.read_bytes()
    assert features_apply() == "ok"
    out = {}

    def differs():
        return [server_ca.differs(str(source)), as_account("hub", lambda: server_ca.differs(str(source)))]

    out["same"] = differs()
    shutil.copyfile(other, source)                       # changed, not yet applied
    out["changed"] = {"differs": differs(), "connects": connects(cfg)}
    out["changed_applied"] = {"apply": features_apply(), "connects": connects(cfg), "differs": differs()[0]}
    source.write_bytes(good)
    assert features_apply() == "ok"
    out["back"] = connects(cfg)

    for name, data in (("damaged_source", b"-----BEGIN CERTIFICATE-----\nnot base64\n-----END CERTIFICATE-----\n"),
                       ("key_in_source", good + b"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"),
                       ("missing_source", None)):
        if data is None:
            source.unlink()
        else:
            source.write_bytes(data)
        out[name] = {"apply": features_apply(), "copy_kept": copy.read_bytes() == server_ca.certificates(good)}
    source.write_bytes(good)

    copy.unlink()
    out["missing_copy"] = connects(cfg)
    copy.write_bytes(b"junk")
    copy.chmod(0o644)
    out["damaged_copy"] = connects(cfg)

    victim = base / "victim"                             # the copy's name is a link: replaced, never written through
    victim.write_text("untouched")
    copy.unlink()
    copy.symlink_to(victim)
    out["linked_copy"] = {"apply": features_apply(), "victim": victim.read_text(), "link": copy.is_symlink(),
                          "connects": connects(cfg)}
    real = base / "real-ca.pem"                          # the owner's name is a link: it is followed
    real.write_bytes(good)
    source.unlink()
    source.symlink_to(real)
    out["linked_source"] = {"apply": features_apply(), "connects": connects(cfg)}
    return out


if __name__ == "__main__":
    case, folder, port, ca, other = sys.argv[1:]
    base = Path(folder)
    accounts(base)
    if case == "states":
        result = states(base, int(port), Path(ca), Path(other))
    else:
        where = {"documented": {}, "settings": {"place": "ca.pem", "mode": 0o644}}[case]
        result = service(base, int(port), Path(ca), Path(other), **where)
    print("RESULT " + json.dumps(result))
