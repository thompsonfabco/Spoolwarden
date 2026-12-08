"""Proving tests for remote PostgreSQL server support (storage spec §7.5)."""
from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

import sw_pg
from fakes import serving
from spoolwarden.enterprise.store import remote
from spoolwarden.enterprise.store.errors import RoleCheckError

_CUSTOM_ROLES: dict[str, str] = {
    "owner": "hub_owner",
    "views": "hub_views",
    "ctx": "hub_ctx",
    "mint": "hub_mint",
    "api": "hub_api",
    "service_r": "hub_service_r",
    "service_w": "hub_service_w",
    "web_r": "hub_web_r",
    "helper_r": "hub_helper_r",
    "helper_w": "hub_helper_w",
    "backup": "hub_backup",
}


def _valid_cfg(**overrides: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "mode": "remote",
        "host": "pg1.corp.example",
        "hostaddr": "10.20.0.15",
        "port": 5432,
        "dbname": "spoolwarden_hub",
        "sslmode": "verify-full",
        "sslrootcert": "/etc/filament-kit/enterprise/db/ca.pem",
        "auth": "cert",
        "min_tls": "TLSv1.3",
        "client_cidr": "10.20.0.40/32",
        "roles": dict(_CUSTOM_ROLES),
    }
    cfg.update(overrides)
    return cfg


def _clean_role_attrs(role_name: str, *, process: str = "service_r", **overrides: Any) -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "rolname": role_name,
        "process": process,
        "current_user": role_name,
        "session_user": role_name,
        "rolsuper": False,
        "rolcreaterole": False,
        "rolcreatedb": False,
        "rolreplication": False,
        "rolbypassrls": False,
        "owns_objects": False,
        "member_of": [],
    }
    attrs.update(overrides)
    return attrs


# ---------------------------------------------------------------------------
# 1. Valid configurations (flat, nested, cert, scram-sha-256, IPv4, IPv6)
# ---------------------------------------------------------------------------


def test_validate_accepts_valid_cert_and_scram_configs() -> None:
    cert_cfg = _valid_cfg(auth="cert", require_auth="none")
    remote.validate_remote_config(
        cert_cfg,
        server_version_num=160000,
        server_encoding="UTF8",
        role_attrs=_clean_role_attrs("hub_service_r", process="service_r"),
    )

    scram_cfg = _valid_cfg(
        auth="scram-sha-256",
        require_auth="scram-sha-256",
        channel_binding="require",
        min_tls="TLSv1.2",
        hostaddr="2001:db8::15",
    )
    remote.validate_remote_config(
        scram_cfg,
        server_version_num=180000,
        server_encoding="UTF8",
        role_attrs=_clean_role_attrs("hub_helper_w", process="helper_w", member_of=["pg_use_reserved_connections"]),
    )

    nested_cfg = {
        "server": {
            "mode": "remote",
            "host": "pg1.corp.example",
            "hostaddr": "10.20.0.15",
            "port": "5432",
            "dbname": "spoolwarden_hub",
            "sslmode": "verify-full",
            "sslrootcert": "/etc/filament-kit/enterprise/db/ca.pem",
            "auth": "cert",
            "min_tls": "TLSv1.3",
        },
        "roles": dict(_CUSTOM_ROLES),
    }
    remote.validate_remote_config(
        nested_cfg,
        server_version_num=170002,
        server_encoding="UTF8",
        role_attrs={
            "hub_owner": {
                "rolsuper": False,
                "rolcreaterole": False,
                "rolcreatedb": False,
                "rolreplication": False,
                "rolbypassrls": False,
                "owns_objects": True,
                "member_of": ["hub_views", "hub_ctx", "hub_mint", "hub_api", "pg_use_reserved_connections"],
                "current_user": "hub_owner",
            },
            "hub_views": {
                "rolsuper": False,
                "rolcreaterole": False,
                "rolcreatedb": False,
                "rolreplication": False,
                "rolbypassrls": False,
                "rolcanlogin": False,
                "owns_objects": True,
            },
            "hub_service_r": _clean_role_attrs("hub_service_r", process="service_r"),
        },
    )


# ---------------------------------------------------------------------------
# 2. Every §7.5 refusal raises RoleCheckError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_sslmode", [None, "", "disable", "allow", "prefer", "require", "verify-ca"])
def test_validate_refuses_non_verify_full_sslmode(bad_sslmode: Any) -> None:
    cfg = _valid_cfg(sslmode=bad_sslmode)
    with pytest.raises(RoleCheckError, match="verify-full"):
        remote.validate_remote_config(cfg)


@pytest.mark.parametrize(
    "bad_rootcert",
    [None, "", "   ", "system", "SYSTEM", "ca.pem", "../ca.pem", "/etc/ca.pem\nsslmode=disable"],
)
def test_validate_refuses_missing_system_or_invalid_sslrootcert(bad_rootcert: Any) -> None:
    cfg = _valid_cfg(sslrootcert=bad_rootcert)
    with pytest.raises(RoleCheckError, match="sslrootcert"):
        remote.validate_remote_config(cfg)


@pytest.mark.parametrize("bad_tls", ["TLSv1", "TLSv1.0", "TLSv1.1", "SSLv3", ""])
def test_validate_refuses_weak_min_tls(bad_tls: str) -> None:
    cfg = _valid_cfg(min_tls=bad_tls)
    with pytest.raises(RoleCheckError, match="TLS"):
        remote.validate_remote_config(cfg)


def test_validate_refuses_conflicting_tls_keys() -> None:
    cfg = _valid_cfg(min_tls="TLSv1.3", ssl_min_protocol_version="TLSv1.2")
    with pytest.raises(RoleCheckError, match="conflicts"):
        remote.validate_remote_config(cfg)


@pytest.mark.parametrize("bad_auth", ["password", "md5", "trust", "none", "", "scram", "gss"])
def test_validate_refuses_weak_or_unknown_auth(bad_auth: str) -> None:
    cfg = _valid_cfg(auth=bad_auth)
    with pytest.raises(RoleCheckError, match="auth"):
        remote.validate_remote_config(cfg)


def test_validate_refuses_missing_auth() -> None:
    cfg = _valid_cfg()
    cfg.pop("auth")
    with pytest.raises(RoleCheckError, match="auth"):
        remote.validate_remote_config(cfg)


@pytest.mark.parametrize(
    "auth,bad_require_auth",
    [
        ("scram-sha-256", "password"),
        ("scram-sha-256", "md5"),
        ("scram-sha-256", "trust"),
        ("scram-sha-256", "none"),
        ("scram-sha-256", "scram-sha-256,md5"),
        ("scram-sha-256", "!password"),
        ("cert", "password"),
        ("cert", "md5"),
        ("cert", "trust"),
        ("cert", "scram-sha-256"),
        (None, "none"),
        (None, "password"),
        (None, "md5"),
        (None, "trust"),
    ],
)
def test_validate_refuses_weak_require_auth(auth: str | None, bad_require_auth: str) -> None:
    cfg = _valid_cfg(require_auth=bad_require_auth)
    if auth is None:
        cfg.pop("auth")
    else:
        cfg["auth"] = auth
    with pytest.raises(RoleCheckError):
        remote.validate_remote_config(cfg)


@pytest.mark.parametrize("bad_cb", ["disable", "prefer"])
def test_validate_refuses_non_require_channel_binding_for_scram(bad_cb: str) -> None:
    cfg = _valid_cfg(auth="scram-sha-256", require_auth="scram-sha-256", channel_binding=bad_cb)
    with pytest.raises(RoleCheckError, match="channel_binding"):
        remote.validate_remote_config(cfg)


def test_validate_refuses_gssencmode_not_disabled() -> None:
    cfg = _valid_cfg(gssencmode="prefer")
    with pytest.raises(RoleCheckError, match="gssencmode"):
        remote.validate_remote_config(cfg)


@pytest.mark.parametrize(
    "bad_ip",
    [None, "", "   ", "pg1.corp.example", "10.20.0.15/32", "0.0.0.0", "::", "224.0.0.1", "fe80::1%eth0"],
)
def test_validate_refuses_missing_or_invalid_pinned_ip(bad_ip: Any) -> None:
    cfg = _valid_cfg(hostaddr=bad_ip)
    with pytest.raises(RoleCheckError, match="hostaddr|pinned IP"):
        remote.validate_remote_config(cfg)


def test_validate_refuses_missing_host_bad_port_and_bad_dbname() -> None:
    with pytest.raises(RoleCheckError, match="host"):
        remote.validate_remote_config(_valid_cfg(host=""))
    for bad_port in (0, 65536, "notaport", True):
        with pytest.raises(RoleCheckError, match="port"):
            remote.validate_remote_config(_valid_cfg(port=bad_port))
    for bad_db in ("", "spoolwarden; DROP TABLE x", "pg_internal", "select"):
        with pytest.raises(RoleCheckError, match="dbname"):
            remote.validate_remote_config(_valid_cfg(dbname=bad_db))


@pytest.mark.parametrize(
    "pair",
    [
        ("service_r", "service_w"),
        ("service_r", "web_r"),
        ("helper_r", "helper_w"),
        ("service_r", "owner"),
        ("service_w", "api"),
        ("backup", "service_r"),
    ],
)
def test_validate_refuses_shared_roles(pair: tuple[str, str]) -> None:
    roles = dict(_CUSTOM_ROLES)
    roles[pair[1]] = roles[pair[0]]
    with pytest.raises(RoleCheckError, match="share"):
        remote.validate_remote_config(_valid_cfg(roles=roles))


@pytest.mark.parametrize("bad_role", ["pg_monitor", "postgres", "select", "hub-r", "Hub_R", "hub_r; --"])
def test_validate_refuses_invalid_role_identifiers(bad_role: str) -> None:
    roles = dict(_CUSTOM_ROLES)
    roles["service_r"] = bad_role
    with pytest.raises(RoleCheckError):
        remote.validate_remote_config(_valid_cfg(roles=roles))


@pytest.mark.parametrize(
    "flag",
    ["rolsuper", "rolcreaterole", "rolcreatedb", "rolreplication", "rolbypassrls"],
)
@pytest.mark.parametrize(
    "role_key",
    ["service_r", "service_w", "web_r", "helper_r", "helper_w", "backup", "owner", "views", "ctx", "mint", "api"],
)
def test_validate_refuses_privileged_role_attributes_on_all_roles(flag: str, role_key: str) -> None:
    role_name = _CUSTOM_ROLES[role_key]
    attrs = {
        "rolname": role_name,
        "process": role_key,
        "rolsuper": False,
        "rolcreaterole": False,
        "rolcreatedb": False,
        "rolreplication": False,
        "rolbypassrls": False,
        flag: True,
    }
    with pytest.raises(RoleCheckError, match=flag):
        remote.validate_remote_config(_valid_cfg(), role_attrs=attrs)


@pytest.mark.parametrize("definer_key", ["views", "ctx", "mint", "api"])
def test_validate_refuses_login_definer_role(definer_key: str) -> None:
    attrs = {
        "rolname": _CUSTOM_ROLES[definer_key],
        "process": definer_key,
        "rolcanlogin": True,
    }
    with pytest.raises(RoleCheckError, match="NOLOGIN"):
        remote.validate_remote_config(_valid_cfg(), role_attrs=attrs)


@pytest.mark.parametrize("runtime_key", ["service_r", "service_w", "web_r", "helper_r", "helper_w", "backup"])
@pytest.mark.parametrize(
    "ownership_kw",
    [
        {"owns_objects": True},
        {"owned_objects": ["public.sneaky"]},
        {"owned_count": 1},
    ],
)
def test_validate_refuses_runtime_role_owning_objects(runtime_key: str, ownership_kw: dict[str, Any]) -> None:
    attrs = _clean_role_attrs(_CUSTOM_ROLES[runtime_key], process=runtime_key, **ownership_kw)
    with pytest.raises(RoleCheckError, match="own"):
        remote.validate_remote_config(_valid_cfg(), role_attrs=attrs)


@pytest.mark.parametrize("runtime_key", ["service_r", "service_w", "web_r", "helper_r", "backup"])
def test_validate_refuses_runtime_role_membership_in_other_or_predefined_roles(runtime_key: str) -> None:
    role_name = _CUSTOM_ROLES[runtime_key]
    with pytest.raises(RoleCheckError, match="member"):
        remote.validate_remote_config(
            _valid_cfg(),
            role_attrs=_clean_role_attrs(role_name, process=runtime_key, member_of=["hub_owner"]),
        )
    with pytest.raises(RoleCheckError, match="member"):
        remote.validate_remote_config(
            _valid_cfg(),
            role_attrs=_clean_role_attrs(role_name, process=runtime_key, member_of=["pg_read_all_data"]),
        )
    with pytest.raises(RoleCheckError, match="member"):
        remote.validate_remote_config(
            _valid_cfg(),
            role_attrs=_clean_role_attrs(role_name, process=runtime_key, member_of=["pg_use_reserved_connections"]),
        )


def test_validate_refuses_current_user_or_session_user_mismatch() -> None:
    with pytest.raises(RoleCheckError, match="current_user"):
        remote.validate_remote_config(
            _valid_cfg(),
            role_attrs=_clean_role_attrs("hub_service_r", process="service_r", current_user="hub_service_w"),
        )
    with pytest.raises(RoleCheckError, match="current_user"):
        remote.validate_remote_config(
            _valid_cfg(),
            role_attrs=_clean_role_attrs("hub_service_r", process="service_r", current_user="postgres"),
        )
    with pytest.raises(RoleCheckError, match="session_user"):
        remote.validate_remote_config(
            _valid_cfg(),
            role_attrs=_clean_role_attrs("hub_service_r", process="service_r", session_user="hub_owner"),
        )


@pytest.mark.parametrize("bad_ver", [150009, 150000, 140012, 130000, 0])
def test_validate_refuses_server_older_than_16(bad_ver: int) -> None:
    with pytest.raises(RoleCheckError, match="160000"):
        remote.validate_remote_config(_valid_cfg(), server_version_num=bad_ver)


@pytest.mark.parametrize("bad_enc", ["SQL_ASCII", "LATIN1", "WIN1252", ""])
def test_validate_refuses_non_utf8_encoding(bad_enc: str) -> None:
    with pytest.raises(RoleCheckError, match="UTF8"):
        remote.validate_remote_config(_valid_cfg(), server_encoding=bad_enc)


# ---------------------------------------------------------------------------
# 3. Drop-in rendering (cert, scram-sha-256, IPv6, unit isolation)
# ---------------------------------------------------------------------------


def test_render_remote_dropins_cert_auth() -> None:
    dropins = remote.render_remote_dropins(_valid_cfg(auth="cert", hostaddr="10.20.0.15"))

    kit_path = Path("/etc/systemd/system/filament-kit.service.d/41-enterprise-db-remote.conf")
    web_path = Path("/etc/systemd/system/filament-kit-web.service.d/41-enterprise-db-remote.conf")
    helper_path = Path("/etc/systemd/system/filament-kit-setup@.service.d/41-enterprise-db-remote.conf")

    assert set(dropins.keys()) == {kit_path, web_path, helper_path}

    kit = dropins[kit_path]
    assert "LoadCredential=db_r.crt:/etc/filament-kit/enterprise/db/service_r.crt\n" in kit
    assert "LoadCredential=db_r.key:/etc/filament-kit/enterprise/db/service_r.key\n" in kit
    assert "LoadCredential=db_w.crt:/etc/filament-kit/enterprise/db/service_w.crt\n" in kit
    assert "LoadCredential=db_w.key:/etc/filament-kit/enterprise/db/service_w.key\n" in kit
    assert "IPAddressAllow=10.20.0.15/32\n" in kit
    for forbidden in ("web_r", "helper_r", "helper_w", "owner", "backup"):
        assert forbidden not in kit

    web = dropins[web_path]
    assert "LoadCredential=db_r.crt:/etc/filament-kit/enterprise/db/web_r.crt\n" in web
    assert "LoadCredential=db_r.key:/etc/filament-kit/enterprise/db/web_r.key\n" in web
    assert "IPAddressAllow=10.20.0.15/32\n" in web
    for forbidden in ("service_r", "service_w", "helper_r", "helper_w", "owner", "backup"):
        assert forbidden not in web

    helper = dropins[helper_path]
    assert "PrivateNetwork=no\n" in helper
    assert "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6\n" in helper
    assert "IPAddressDeny=any\n" in helper
    assert "IPAddressAllow=10.20.0.15/32\n" in helper
    assert "LoadCredential=" not in helper

    for text in dropins.values():
        for line in text.split("\n"):
            assert re.fullmatch(r"[\x20-\x7e]*", line)


def test_render_remote_dropins_scram_and_ipv6() -> None:
    dropins = remote.render_remote_dropins(_valid_cfg(auth="scram-sha-256", hostaddr="2001:db8::15"))

    kit = dropins[Path("/etc/systemd/system/filament-kit.service.d/41-enterprise-db-remote.conf")]
    web = dropins[Path("/etc/systemd/system/filament-kit-web.service.d/41-enterprise-db-remote.conf")]
    helper = dropins[Path("/etc/systemd/system/filament-kit-setup@.service.d/41-enterprise-db-remote.conf")]

    assert "LoadCredential=db_r.pass:/etc/filament-kit/enterprise/db/service_r.pass\n" in kit
    assert "LoadCredential=db_w.pass:/etc/filament-kit/enterprise/db/service_w.pass\n" in kit
    assert "LoadCredential=db_r.pass:/etc/filament-kit/enterprise/db/web_r.pass\n" in web
    assert "IPAddressAllow=2001:db8::15/128\n" in kit
    assert "IPAddressAllow=2001:db8::15/128\n" in web
    assert "IPAddressAllow=2001:db8::15/128\n" in helper


def test_render_remote_dropins_refuses_invalid_cfg() -> None:
    with pytest.raises(RoleCheckError):
        remote.render_remote_dropins(_valid_cfg(hostaddr=""))
    with pytest.raises(RoleCheckError):
        remote.render_remote_dropins(_valid_cfg(sslmode="require"))


# ---------------------------------------------------------------------------
# 4. DBA setup & uninstall drop script rendering
# ---------------------------------------------------------------------------


def test_render_dba_script_contains_all_11_roles_grants_settings_and_hba() -> None:
    sql = remote.render_dba_script(_valid_cfg(auth="cert", client_cidr="10.20.0.40/32"))

    for role_name in _CUSTOM_ROLES.values():
        assert f"CREATE ROLE {role_name} " in sql

    assert "CREATE ROLE hub_mint NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;" in sql
    assert "GRANT hub_views TO hub_owner WITH INHERIT FALSE, SET TRUE;" in sql
    assert "GRANT hub_ctx TO hub_owner WITH INHERIT FALSE, SET TRUE;" in sql
    assert "GRANT hub_mint TO hub_owner WITH INHERIT FALSE, SET TRUE;" in sql
    assert "GRANT hub_api TO hub_owner WITH INHERIT FALSE, SET TRUE;" in sql
    assert "GRANT pg_use_reserved_connections TO hub_helper_w, hub_owner WITH INHERIT TRUE;" in sql
    assert (
        "CREATE DATABASE spoolwarden_hub OWNER hub_owner ENCODING 'UTF8' "
        "LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0;"
    ) in sql
    assert "ALTER DATABASE spoolwarden_hub SET timezone = 'UTC';" in sql
    assert "REVOKE ALL ON DATABASE spoolwarden_hub FROM PUBLIC;" in sql
    assert (
        "GRANT CONNECT ON DATABASE spoolwarden_hub TO "
        "hub_service_r, hub_service_w, hub_web_r, hub_helper_r, hub_helper_w, hub_backup;"
    ) in sql
    assert "ALTER ROLE hub_service_r SET default_transaction_read_only = on;" in sql
    assert "ALTER ROLE hub_service_r SET search_path = pg_catalog;" in sql
    # in the Enterprise database: advisory-lock and large-object functions closed to login roles
    acl = "\\connect spoolwarden_hub\n" + "\n".join(remote.render_catalog_acl(_CUSTOM_ROLES)) + "\n"
    assert acl in sql
    assert sql.index("CREATE DATABASE spoolwarden_hub") < sql.index(acl)
    assert "GRANT EXECUTE ON FUNCTION pg_catalog.pg_advisory_xact_lock(bigint) TO hub_mint, hub_api, hub_helper_w, hub_owner;" in sql
    assert (
        "-- hostssl  spoolwarden_hub  "
        "hub_service_r,hub_service_w,hub_web_r,hub_helper_r,hub_helper_w,hub_owner,hub_backup  "
        "10.20.0.40/32  cert"
    ) in sql

    scram_sql = remote.render_dba_script(_valid_cfg(auth="scram-sha-256", client_cidr="10.20.0.40/32"))
    assert "10.20.0.40/32  scram-sha-256" in scram_sql


def test_render_dba_drop_script_drops_db_and_all_11_roles() -> None:
    sql = remote.render_dba_drop_script(_valid_cfg())
    assert "DROP DATABASE IF EXISTS spoolwarden_hub WITH (FORCE);" in sql
    for role_name in _CUSTOM_ROLES.values():
        assert f"DROP ROLE IF EXISTS {role_name};" in sql


# ---------------------------------------------------------------------------
# 5. Live TLS PostgreSQL cluster test (DBA script + verify-full cert & SCRAM + drop)
# ---------------------------------------------------------------------------


def _free_tcp_port() -> int:
    """A port for the TLS cluster from this worker's own range (fakes/serving.py), below the system's dynamic ports:
    a port the system handed out and took back is the next one it hands to any other process's connection or
    listener, so postgres could find it taken before it binds it."""
    return serving.free_port()


def test_the_tls_cluster_port_is_never_one_the_system_hands_out() -> None:
    """Every loopback connection and every bind to port 0 on the box draws from the dynamic range; the TLS cluster's
    port comes from below it, so nothing else takes it between the pick and the postgres start."""
    dynamic_low = serving._ephemeral_low() or 49152          # Windows: its dynamic range starts at 49152
    ports = {_free_tcp_port() for _ in range(20)}
    assert all(0 < p < dynamic_low for p in ports), sorted(ports)


def _generate_tls_pki(pki_dir: Path, server_dns: str, client_roles: list[str]) -> dict[str, Path]:
    """Generate a test CA, server cert (SAN=server_dns), and client certs (CN=role) via cryptography."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    pki_dir.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc)
    nb = now - dt.timedelta(hours=1)
    na = now + dt.timedelta(days=7)

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Spoolwarden Test Remote DB CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(nb)
        .not_valid_after(na)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_pem = pki_dir / "ca.pem"
    ca_pem.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    paths: dict[str, Path] = {"ca": ca_pem}

    def _write_key_cert(prefix: str, key: Any, cert: Any) -> None:
        crt_path = pki_dir / f"{prefix}.crt"
        key_path = pki_dir / f"{prefix}.key"
        crt_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        os.chmod(key_path, 0o600)
        paths[f"{prefix}_crt"] = crt_path
        paths[f"{prefix}_key"] = key_path

    srv_key = ec.generate_private_key(ec.SECP256R1())
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, server_dns)]))
        .issuer_name(ca_name)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(nb)
        .not_valid_after(na)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(server_dns)]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    _write_key_cert("server", srv_key, srv_cert)

    for role in client_roles:
        cli_key = ec.generate_private_key(ec.SECP256R1())
        cli_cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, role)]))
            .issuer_name(ca_name)
            .public_key(cli_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(nb)
            .not_valid_after(na)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        _write_key_cert(role, cli_key, cli_cert)

    return paths


def _extract_hostssl_line(dba_sql: str) -> str:
    for line in dba_sql.splitlines():
        stripped = line.lstrip("- ").strip()
        if stripped.startswith("hostssl "):
            return stripped
    raise AssertionError("DBA script did not include a hostssl pg_hba.conf line")


def _query_live_role_attrs(conn: Any, process_key: str) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute("SELECT current_user, session_user")
        cur_user, ses_user = cur.fetchone()
        cur.execute(
            "SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls, rolcanlogin "
            "FROM pg_catalog.pg_roles WHERE rolname = current_user"
        )
        row = cur.fetchone()
        cur.execute(
            "SELECT ("
            "  SELECT count(*) FROM pg_catalog.pg_class c "
            "  JOIN pg_catalog.pg_roles r ON r.oid = c.relowner "
            "  WHERE r.rolname = current_user"
            ") + ("
            "  SELECT count(*) FROM pg_catalog.pg_proc p "
            "  JOIN pg_catalog.pg_roles r ON r.oid = p.proowner "
            "  WHERE r.rolname = current_user"
            ")"
        )
        owned_count = int(cur.fetchone()[0])
        cur.execute(
            "SELECT g.rolname FROM pg_catalog.pg_auth_members m "
            "JOIN pg_catalog.pg_roles g ON g.oid = m.roleid "
            "JOIN pg_catalog.pg_roles u ON u.oid = m.member "
            "WHERE u.rolname = current_user"
        )
        members = [r[0] for r in cur.fetchall()]
    return {
        "process": process_key,
        "rolname": row[0],
        "current_user": cur_user,
        "session_user": ses_user,
        "rolsuper": bool(row[1]),
        "rolcreaterole": bool(row[2]),
        "rolcreatedb": bool(row[3]),
        "rolreplication": bool(row[4]),
        "rolbypassrls": bool(row[5]),
        "rolcanlogin": bool(row[6]),
        "owned_count": owned_count,
        "member_of": members,
    }


def test_tls_cluster_dba_script_cert_scram_and_drop(pg_cluster: Any, tmp_path: Path, request: Any) -> None:
    """Spin up a real TLS PostgreSQL 16+ cluster, run render_dba_script, verify cert & SCRAM, then drop."""
    import psycopg
    from psycopg import sql

    bin_dir = Path(pg_cluster.bin_dir)
    is_windows = sys.platform.startswith("win")
    data_root = sw_pg.pg_data_root("tls", tmp_path)
    data_dir = data_root / "pgdata"
    if is_windows:
        sock_dir = tmp_path / "sock"
        sock_dir.mkdir(mode=0o700)
    else:
        # not below tmp_path: <sock_dir>/.s.PGSQL.<port> must stay under the 108-byte Unix socket path limit
        sock_dir = Path(tempfile.mkdtemp(prefix="fktls-"))
        request.addfinalizer(lambda: shutil.rmtree(sock_dir, ignore_errors=True))
    os.chmod(sock_dir, 0o700)
    # Windows has no Unix socket directory: the superuser connects over loopback TCP there
    admin_host = "127.0.0.1" if is_windows else str(sock_dir)
    admin_hba = "host all postgres 127.0.0.1/32 trust\n" if is_windows else "local all postgres trust\n"
    log_file = data_root / "pg.log"
    tcp_port = _free_tcp_port()
    server_dns = "pg.remote.test"

    login_roles = [_CUSTOM_ROLES[k] for k in remote.LOGIN_ROLE_KEYS]
    # beside the data directory: on Windows the server runs under pg_ctl's restricted token, which cannot enter
    # pytest's private basetemp, so certificates there cannot be read and the server stops at start
    pki = _generate_tls_pki((data_root if is_windows else tmp_path) / "pki", server_dns, login_roles)

    subprocess.run(
        [
            str(bin_dir / "initdb"),
            "-D", str(data_dir),
            "-U", "postgres",
            "--auth=trust",
            "--no-sync",
            "-E", "UTF8",
            "--locale=C",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )

    conf_extra = (
        f"listen_addresses = '127.0.0.1'\n"
        f"port = {tcp_port}\n"
        + ("" if is_windows else f"unix_socket_directories = '{sock_dir}'\n")
        + f"max_connections = 60\n"
        f"reserved_connections = 4\n"
        f"password_encryption = 'scram-sha-256'\n"
        f"ssl = on\n"
        # forward slashes: postgresql.conf reads a backslash in a quoted value as an escape (C:\Users -> C:Users)
        f"ssl_ca_file = '{Path(pki['ca']).as_posix()}'\n"
        f"ssl_cert_file = '{Path(pki['server_crt']).as_posix()}'\n"
        f"ssl_key_file = '{Path(pki['server_key']).as_posix()}'\n"
        f"ssl_min_protocol_version = 'TLSv1.3'\n"
        f"fsync = off\n"
        f"synchronous_commit = off\n"
        f"full_page_writes = off\n"
        f"timezone = 'UTC'\n"
    )
    with (data_dir / "postgresql.conf").open("a", encoding="utf-8") as fh:
        fh.write("\n" + conf_extra)

    cert_cfg = _valid_cfg(
        host=server_dns,
        hostaddr="127.0.0.1",
        port=tcp_port,
        sslrootcert=str(pki["ca"]),
        auth="cert",
        min_tls="TLSv1.3",
        client_cidr="127.0.0.1/32",
    )
    dba_sql = remote.render_dba_script(cert_cfg)
    hba_cert_line = _extract_hostssl_line(dba_sql)

    (data_dir / "pg_hba.conf").write_text(
        admin_hba
        + f"{hba_cert_line}\n"
        "host all all 0.0.0.0/0 reject\n"
        "host all all ::/0 reject\n",
        encoding="utf-8",
    )

    try:
        # no pipes, as sw_pg's PgCluster.start: the server pg_ctl leaves running inherits pg_ctl's handles, so a captured
        # start waits for an end of file that never comes (on Windows even past the timeout); its output goes to log_file
        started = subprocess.run(
            [str(bin_dir / "pg_ctl"), "-D", str(data_dir), "-l", str(log_file), "-w", "-t", "60", "start"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            check=False,
            timeout=75,
        )
        if started.returncode != 0:
            tail = log_file.read_text(encoding="utf-8", errors="replace")[-4000:].strip() if log_file.is_file() else ""
            raise RuntimeError(f"pg_ctl start failed ({started.returncode}): {tail}")

        # 1. Run rendered DBA setup script verbatim via psql as postgres superuser.
        dba_file = tmp_path / "dba_setup.sql"
        dba_file.write_text(dba_sql, encoding="utf-8")
        subprocess.run(
            [
                str(bin_dir / "psql"),
                "-X",
                "-v", "ON_ERROR_STOP=1",
                "-h", admin_host,
                "-p", str(tcp_port),
                "-U", "postgres",
                "-d", "postgres",
                "-f", str(dba_file),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )

        # 2. Connect over TLS verify-full + cert auth as every single one of the 7 login roles.
        for key in remote.LOGIN_ROLE_KEYS:
            role_name = _CUSTOM_ROLES[key]
            with psycopg.connect(
                host=server_dns,
                hostaddr="127.0.0.1",
                port=tcp_port,
                dbname="spoolwarden_hub",
                user=role_name,
                sslmode="verify-full",
                sslrootcert=str(pki["ca"]),
                sslcert=str(pki[f"{role_name}_crt"]),
                sslkey=str(pki[f"{role_name}_key"]),
                ssl_min_protocol_version="TLSv1.3",
                gssencmode="disable",
                require_auth="none",
                connect_timeout=5,
                autocommit=True,
            ) as conn:
                with conn.cursor() as cur:
                    cur.execute("SHOW server_version_num")
                    ver_num = int(cur.fetchone()[0])
                    cur.execute("SHOW server_encoding")
                    enc = str(cur.fetchone()[0])
                    cur.execute("SHOW default_transaction_read_only")
                    ro = str(cur.fetchone()[0])
                    cur.execute("SHOW search_path")
                    sp = str(cur.fetchone()[0])

                live_attrs = _query_live_role_attrs(conn, key)
                remote.validate_remote_config(
                    cert_cfg,
                    server_version_num=ver_num,
                    server_encoding=enc,
                    role_attrs=live_attrs,
                )

                if key in ("service_r", "web_r", "helper_r", "backup"):
                    assert ro == "on"
                else:
                    assert ro == "off"
                if key != "owner":
                    assert sp == "pg_catalog"
                else:
                    with conn.cursor() as cur:
                        for definer_key in remote.DEFINER_ROLE_KEYS:
                            cur.execute(
                                sql.SQL("SET ROLE {}").format(sql.Identifier(_CUSTOM_ROLES[definer_key]))
                            )
                            cur.execute("SELECT current_user")
                            assert cur.fetchone()[0] == _CUSTOM_ROLES[definer_key]
                            cur.execute("RESET ROLE")

        # 3. Verify pg_use_reserved_connections WITH INHERIT TRUE on helper_w and owner.
        with psycopg.connect(
            host=admin_host,
            port=tcp_port,
            dbname="postgres",
            user="postgres",
            autocommit=True,
        ) as admin_conn:
            with admin_conn.cursor() as cur:
                cur.execute(
                    "SELECT u.rolname, m.inherit_option "
                    "FROM pg_catalog.pg_auth_members m "
                    "JOIN pg_catalog.pg_roles g ON g.oid = m.roleid "
                    "JOIN pg_catalog.pg_roles u ON u.oid = m.member "
                    "WHERE g.rolname = %s ORDER BY u.rolname",
                    ("pg_use_reserved_connections",),
                )
                reserved_grants = {r[0]: bool(r[1]) for r in cur.fetchall()}
                assert reserved_grants.get("hub_helper_w") is True
                assert reserved_grants.get("hub_owner") is True

        # 4. Verify live TLS verify-full hostname mismatch, non-TLS, and cert CN mismatch are rejected.
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(
                host="wrong-host.remote.test",
                hostaddr="127.0.0.1",
                port=tcp_port,
                dbname="spoolwarden_hub",
                user="hub_service_r",
                sslmode="verify-full",
                sslrootcert=str(pki["ca"]),
                sslcert=str(pki["hub_service_r_crt"]),
                sslkey=str(pki["hub_service_r_key"]),
                connect_timeout=5,
            )

        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(
                host=server_dns,
                hostaddr="127.0.0.1",
                port=tcp_port,
                dbname="spoolwarden_hub",
                user="hub_service_r",
                sslmode="disable",
                connect_timeout=5,
            )

        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(
                host=server_dns,
                hostaddr="127.0.0.1",
                port=tcp_port,
                dbname="spoolwarden_hub",
                user="hub_helper_w",
                sslmode="verify-full",
                sslrootcert=str(pki["ca"]),
                sslcert=str(pki["hub_service_r_crt"]),
                sslkey=str(pki["hub_service_r_key"]),
                connect_timeout=5,
            )

        # 5. Verify live violation detected when a runtime role is granted another configured role.
        with psycopg.connect(
            host=admin_host,
            port=tcp_port,
            dbname="postgres",
            user="postgres",
            autocommit=True,
        ) as admin_conn:
            with admin_conn.cursor() as cur:
                cur.execute("GRANT hub_service_w TO hub_service_r")
            try:
                with psycopg.connect(
                    host=server_dns,
                    hostaddr="127.0.0.1",
                    port=tcp_port,
                    dbname="spoolwarden_hub",
                    user="hub_service_r",
                    sslmode="verify-full",
                    sslrootcert=str(pki["ca"]),
                    sslcert=str(pki["hub_service_r_crt"]),
                    sslkey=str(pki["hub_service_r_key"]),
                    require_auth="none",
                    connect_timeout=5,
                    autocommit=True,
                ) as bad_conn:
                    bad_attrs = _query_live_role_attrs(bad_conn, "service_r")
                with pytest.raises(RoleCheckError, match="member"):
                    remote.validate_remote_config(
                        cert_cfg,
                        server_version_num=160000,
                        server_encoding="UTF8",
                        role_attrs=bad_attrs,
                    )
            finally:
                with admin_conn.cursor() as cur:
                    cur.execute("REVOKE hub_service_w FROM hub_service_r")

        # 6. Verify SCRAM-SHA-256 + channel_binding=require over TLS verify-full.
        scram_cfg = _valid_cfg(
            host=server_dns,
            hostaddr="127.0.0.1",
            port=tcp_port,
            sslrootcert=str(pki["ca"]),
            auth="scram-sha-256",
            require_auth="scram-sha-256",
            channel_binding="require",
            min_tls="TLSv1.3",
            client_cidr="127.0.0.1/32",
        )
        scram_sql = remote.render_dba_script(scram_cfg)
        hba_scram_line = _extract_hostssl_line(scram_sql)
        scram_pass = "test-scram-passphrase-2026"
        with psycopg.connect(
            host=admin_host,
            port=tcp_port,
            dbname="postgres",
            user="postgres",
            autocommit=True,
        ) as admin_conn:
            with admin_conn.cursor() as cur:
                cur.execute("SET password_encryption = 'scram-sha-256'")
                cur.execute(
                    sql.SQL("ALTER ROLE {} WITH PASSWORD {}").format(
                        sql.Identifier("hub_service_r"),
                        sql.Literal(scram_pass),
                    )
                )

        (data_dir / "pg_hba.conf").write_text(
            admin_hba
            + f"{hba_scram_line}\n"
            "host all all 0.0.0.0/0 reject\n"
            "host all all ::/0 reject\n",
            encoding="utf-8",
        )
        subprocess.run(
            [str(bin_dir / "pg_ctl"), "-D", str(data_dir), "reload"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )

        passfile = tmp_path / "service_r.pass"
        passfile.write_text(f"{server_dns}:{tcp_port}:spoolwarden_hub:hub_service_r:{scram_pass}\n", encoding="utf-8")
        os.chmod(passfile, 0o600)

        with psycopg.connect(
            host=server_dns,
            hostaddr="127.0.0.1",
            port=tcp_port,
            dbname="spoolwarden_hub",
            user="hub_service_r",
            passfile=str(passfile),
            sslmode="verify-full",
            sslrootcert=str(pki["ca"]),
            ssl_min_protocol_version="TLSv1.3",
            gssencmode="disable",
            require_auth="scram-sha-256",
            channel_binding="require",
            connect_timeout=5,
            autocommit=True,
        ) as scram_conn:
            live_attrs = _query_live_role_attrs(scram_conn, "service_r")
            remote.validate_remote_config(
                scram_cfg,
                server_version_num=160000,
                server_encoding="UTF8",
                role_attrs=live_attrs,
            )

        # 7. Run rendered DBA drop script verbatim via psql and confirm DB + all 11 roles are removed.
        drop_file = tmp_path / "dba_drop.sql"
        drop_file.write_text(remote.render_dba_drop_script(cert_cfg), encoding="utf-8")
        subprocess.run(
            [
                str(bin_dir / "psql"),
                "-X",
                "-v", "ON_ERROR_STOP=1",
                "-h", admin_host,
                "-p", str(tcp_port),
                "-U", "postgres",
                "-d", "postgres",
                "-f", str(drop_file),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )

        with psycopg.connect(
            host=admin_host,
            port=tcp_port,
            dbname="postgres",
            user="postgres",
            autocommit=True,
        ) as admin_conn:
            with admin_conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_catalog.pg_database WHERE datname = %s", ("spoolwarden_hub",))
                assert cur.fetchone() is None
                cur.execute(
                    "SELECT rolname FROM pg_catalog.pg_roles WHERE rolname = ANY(%s)",
                    (list(_CUSTOM_ROLES.values()),),
                )
                assert cur.fetchall() == []
    finally:
        subprocess.run(
            [str(bin_dir / "pg_ctl"), "-D", str(data_dir), "-m", "immediate", "stop"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if data_root != tmp_path:
            shutil.rmtree(data_root, ignore_errors=True)
