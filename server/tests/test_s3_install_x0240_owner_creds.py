"""RTA-X0240: the owner's remote credentials come from systemd's CREDENTIALS_DIRECTORY or database.xml's
credentials_dir, as every other role's do, not always from etc/enterprise/db."""
from __future__ import annotations

from pathlib import Path

import pytest

from spoolwarden import config
from spoolwarden.enterprise.store import admin_ops


def _remote_db_xml(tmp_path: Path, **server_attrs: str) -> Path:
    attrs = {"mode": "remote", "host": "db.example.test", "port": "5432", "dbname": "spoolwarden",
             "sslrootcert": "/etc/ssl/certs/ca.pem", "auth": "cert", **server_attrs}
    text = " ".join(f'{k}="{v}"' for k, v in attrs.items())
    p = tmp_path / "database.xml"
    p.write_text(f'<enterprise-database version="1"><server {text}/><roles owner="sw_owner"/></enterprise-database>\n',
                 encoding="utf-8")
    return p


@pytest.fixture
def remote_ok(monkeypatch):
    """The remote checks that need a real server are left out: only the credential paths are looked at."""
    from spoolwarden.enterprise.store import remote
    monkeypatch.setattr(remote, "validate_remote_config", lambda cfg: None)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    from spoolwarden.enterprise.store import server_ca
    monkeypatch.setattr(server_ca, "require", lambda: "/etc/ssl/certs/ca.pem")    # nor the CA copy


def test_x0240_the_owner_uses_the_credentials_dir_of_database_xml(tmp_path, remote_ok):
    kw = admin_ops._owner_connect_kwargs(_remote_db_xml(tmp_path, credentials_dir="/srv/pg-creds"))
    assert Path(kw["sslcert"]) == Path("/srv/pg-creds/owner.crt")
    assert Path(kw["sslkey"]) == Path("/srv/pg-creds/owner.key")


def test_x0240_the_owner_uses_systemds_credentials_directory_first(tmp_path, remote_ok, monkeypatch):
    creds = tmp_path / "creds"
    creds.mkdir()
    (creds / "owner.pass").write_text("x")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(creds))
    kw = admin_ops._owner_connect_kwargs(_remote_db_xml(tmp_path, auth="scram", credentials_dir="/srv/pg-creds"))
    assert Path(kw["passfile"]) == creds / "owner.pass"


def test_x0240_without_either_the_owner_keeps_etc_enterprise_db(tmp_path, remote_ok):
    kw = admin_ops._owner_connect_kwargs(_remote_db_xml(tmp_path))
    assert Path(kw["sslcert"]) == config.paths().etc / "enterprise" / "db" / "owner.crt"
