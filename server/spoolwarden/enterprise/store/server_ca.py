"""The program's own copy of a remote PostgreSQL server's CA certificates (D676). The owner names a file in
database.xml; it may lie in a folder only root can open. Each apply reads it as root and writes its certificates, and
nothing else, to etc/enterprise/db-ca.pem, which every account that connects may read and only root may write. Every
remote connection trusts that copy. A copy that is missing or damaged refuses the connection: the server's name and
certificate are never checked less."""
from __future__ import annotations

import os
import re
import secrets
import ssl
import stat
from pathlib import Path

from ... import config, perms, safe_fs
from .errors import RoleCheckError

NAME = "db-ca.pem"                    # the copy's name in etc/enterprise
COMMAND = "sudo spoolwarden features apply"    # what makes the copy again
MAX_BYTES = 1024 * 1024               # no CA bundle is larger; a longer file is not one
_BLOCK = re.compile(rb"-----BEGIN ([^\r\n-]+)-----.*?-----END \1-----", re.S)    # one PEM block and its label


def path() -> Path:
    """Where the copy lives."""
    return config.paths().etc / "enterprise" / NAME


def certificates(data: bytes) -> bytes:
    """The certificates in `data`, PEM, without the text around them. ValueError unless it holds at least one, each of
    them loads as a certificate, so a key beside them is refused."""
    blocks = list(_BLOCK.finditer(data))
    if not blocks or len(blocks) != data.count(b"-----BEGIN "):
        raise ValueError("it holds no complete PEM certificate")
    for block in blocks:      # each block must load as a certificate: a key must never reach the copy
        try:
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=block.group(0).decode("ascii"))
        except (ssl.SSLError, ValueError) as exc:
            raise ValueError("a certificate in it cannot be read") from exc
    return b"".join(b.group(0).replace(b"\r\n", b"\n") + b"\n" for b in blocks)


def _read(source: Path) -> bytes:
    """The bytes of a regular file (a link to one is followed: the owner names it); never waits on a FIFO."""
    fd = os.open(source, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{source} is not a file")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read(MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_BYTES:
        raise ValueError("it is too large for a CA file")
    return data


def sync(source: str) -> None:
    """Make the copy from the owner's file `source`, whole (a new file renamed over the old one, never through a
    link). RoleCheckError when the file cannot be read or is not certificates; the copy is then left as it was."""
    try:
        data = certificates(_read(Path(source)))
    except (OSError, ValueError) as exc:
        raise RoleCheckError(f"the database server's CA file {source!r} cannot be used: {exc}",
                             check="server_ca") from exc
    target = path()
    tmp_name = f".{NAME}.{secrets.token_hex(6)}.tmp"
    if not safe_fs.supported():        # no descriptor-relative calls (Windows): there is no remote install there
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return
    dfd = safe_fs.open_dir_of(target.parent, create=True)
    try:
        fd = safe_fs.open_file(dfd, tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, where=target.parent / tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                key = perms.key_of(target)
                if perms.supported() and key is not None:
                    perms.apply(key, fh.fileno())
                else:
                    os.fchmod(fh.fileno(), 0o644)
                os.fsync(fh.fileno())
            try:
                st = os.stat(NAME, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                st = None
            if st is not None and (stat.S_ISLNK(st.st_mode) or st.st_nlink > 1):
                os.unlink(NAME, dir_fd=dfd)    # the name is ours: a link there goes, what it points to stays
            safe_fs.replace(dfd, tmp_name, NAME, where=target)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=dfd)
            except OSError:
                pass
            raise
    finally:
        os.close(dfd)
    safe_fs.fsync_dir(target.parent)


def remove() -> None:
    """A local database has no server CA."""
    safe_fs.unlink(path(), missing_ok=True)


def problem() -> str | None:
    """'missing' or 'damaged' when the copy cannot be trusted with a connection, else None."""
    try:
        certificates(_read(path()))
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError):
        return "damaged"
    return None


def require() -> str:
    """The copy's path for a connection; RoleCheckError naming the command when it cannot be used."""
    what = problem()
    if what is not None:
        raise RoleCheckError(f"the copy of the database server's CA certificate ({path()}) is {what}, so the server "
                             f"is not trusted: {COMMAND}", check="server_ca")
    return str(path())


def differs(source: str) -> bool | None:
    """Whether the owner's file now holds other certificates than the copy; None when this account cannot tell."""
    try:
        theirs = _read(Path(source))
        ours = certificates(_read(path()))
    except (OSError, ValueError):
        return None
    try:
        return certificates(theirs) != ours
    except ValueError:
        return True
