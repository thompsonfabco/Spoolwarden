"""Check a retained backup and optionally restore its data into a private, disposable directory."""
from __future__ import annotations

import json
from contextlib import closing

from .. import backup_crypt, backup_io as bio, modules
from ..inventory_database import verify_snapshot
from .archive import listing, open_for_download
from .policy import WEBHOOK_DB, InDemo, NATIVE_MEMBER, BackupError, _scratch_parent, read_password
from .verifier import verify

_SCRATCH = ".assurance-"  # starts the name of a check's private folder in the backups folder


def _archive_config(zf):
    name = "files/etc/filament-kit/config.json"
    if name not in zf.namelist():
        return {}
    with bio.member(zf, name) as fh:
        raw = fh.read(1_048_577)
    if len(raw) > 1_048_576:
        raise BackupError("the archived configuration is too large")
    return json.loads(raw)


def _generation(zf, cfg, manifest):
    url = cfg.get("spoolman_url")
    if not isinstance(url, str) or not url:
        return None
    member = bio.inventory_epoch_member(cfg)
    if not any("files/"+item.root+"/"+item.path == member for item in manifest.files):
        return None
    with bio.member(zf, member) as fh:
        raw = fh.read(65)
    if len(raw) != 64 or any(b not in b"0123456789abcdef" for b in raw):
        return None
    return raw.decode("ascii")


def _coverage(zf, manifest, cfg=None):
    cfg = _archive_config(zf) if cfg is None else cfg
    if not cfg:
        return "unknown"
    backend = cfg.get("inventory_backend", "spoolman")
    if backend == "native":
        if manifest.native_inventory:
            return "native"
        # a Hub that keeps its data in PostgreSQL has the inventory in the dump, and no file of its own
        return "native" if manifest.enterprise_db and bio.enterprise_dump_holds_inventory(manifest.enterprise_db_xml) else "missing"
    if backend != "spoolman" or not modules._not_a_remote_url(cfg.get("spoolman_url") or ""):
        return "external"
    return "spoolman" if manifest.spoolman else "missing"


def _drill(zf, manifest, target, coverage):
    # The verifier has checked all names, lengths and hashes. Rebuild regular data in the private tree only.
    def copy(name, destination):
        bio.make_dirs(destination.parent)
        bio.extract_member(zf, name, destination)

    from ..rule_journal import FILE as RULE_JOURNAL
    copied = 0
    for item in manifest.files:
        if item.root == "var/lib/filament-kit" and (item.path == RULE_JOURNAL or item.path.startswith(RULE_JOURNAL + "/")):
            continue
        destination = target / item.root / item.path
        copy(f"files/{item.root}/{item.path}", destination)
        if item.root == "var/lib/filament-kit" and item.path == WEBHOOK_DB:
            bio.disarm_restored_webhooks(destination)
        copied += 1
    if coverage in ("native", "spoolman") and manifest.inventory:     # not one that is in the dump
        db_path = target / "inventory.db"
        copy(NATIVE_MEMBER if manifest.native_inventory else "spoolman/spoolman.db", db_path)
        with closing(bio.sqlite_ro(db_path)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise BackupError("the isolated inventory database failed its consistency check")
            if coverage == "native":
                verify_snapshot(db)
    if manifest.enterprise_db:
        copy("enterprise/spoolwarden.dump", target / "enterprise.dump")
    return copied


def inspect_retained(name, drill=False):
    from .. import demo
    if demo.is_on():
        raise InDemo()
    entry = next((row for row in listing() if row.name == name), None)
    if entry is None:
        raise BackupError("no such backup")
    password = read_password() if entry.encrypted else None
    if entry.encrypted and not password:
        return {"integrity": "unverified", "drill": "unverified", "inventory": "unknown", "enterprise": False}
    parent = _scratch_parent()
    if parent is not None:
        bio.remove_dead_scratch(parent, _SCRATCH)      # what a check ended by its time limit left
    with bio.scratch_dir(None, _SCRATCH) if parent is None else bio.owned_scratch_dir(parent, _SCRATCH) as scratch:
        path = scratch / "candidate"
        try:
            fd, _ = open_for_download(name, password)
            with bio.fdopen(fd, "rb") as src, bio.create_excl(path) as dst:
                bio.copy_stream(src, dst)
            if entry.encrypted:
                plain = scratch / "plain.zip"
                bio.decrypt_file(path, plain, password)
                path = plain
            manifest = verify(path, with_host_files=True)
            enterprise_status = None
            if manifest.enterprise_db:
                sidecar = scratch / "dump.manifest.xml"
                bio.write_file(sidecar, manifest.enterprise_db_xml)
                enterprise_status = bio.enterprise_archive_status(sidecar, manifest.enterprise_db.sha256)
            copied = None
            production_blobs = None
            with bio.open_zip(path) as zf:
                cfg = _archive_config(zf)
                coverage = _coverage(zf, manifest, cfg)
                generation = _generation(zf, cfg, manifest)
                if drill:
                    isolated = scratch / "isolated"
                    copied = _drill(zf, manifest, isolated, coverage)
                    if manifest.enterprise_db_xml:
                        production_blobs = bio.verify_isolated_production_blobs(
                            manifest.enterprise_db_xml,
                            isolated / "var/lib/filament-kit/production/artifacts",
                            isolated / "enterprise.dump",
                        )
        except (ValueError, bio.SqliteError, backup_crypt.WrongPasswordOrDamaged) as exc:
            raise BackupError("the archived data could not be verified") from exc
        result = {"integrity": "verified", "drill": "isolated" if drill else "unchecked",
                  "inventory": coverage, "enterprise": enterprise_status, "files": len(manifest.files), "restored_files": copied,
                  "created": manifest.created, "host": manifest.host, "generation": generation, "source": manifest.source}
        if production_blobs is not None:
            result["production_blobs"] = production_blobs
        return result
