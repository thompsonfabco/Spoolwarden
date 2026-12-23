"""The program's own copy of a remote PostgreSQL server's CA certificates (D676). The owner names a file in
database.xml; it may lie in a folder only root can open. Each apply reads it as root and writes its certificates,
written anew from their parsed form, and nothing else, to etc/enterprise/db-ca.pem, which every account that connects may read and only root may write. Every
remote connection trusts that copy. A copy that is missing or damaged refuses the connection: the server's name and
certificate are never checked less."""
from __future__ import annotations

import base64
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
_BEGIN = rb"(?m)^(?:\xef\xbb\xbf)?-----BEGIN "    # where OpenSSL starts a PEM block: a line's start, not inside a comment
_LABEL = re.compile(_BEGIN + rb"([^\r\n]*)")       # what each block line says it holds
_BLOCK = re.compile(_BEGIN + rb"([^\r\n-]+)-----(.*?)^-----END \1-----", re.S | re.M)    # one block: label and body
_CERTIFICATE = (b"CERTIFICATE", b"X509 CERTIFICATE")    # the labels taken over; a revocation list and others are not
_LEFTOVER = re.compile(r"\.db-ca\.pem\.[0-9a-f]{12}\.tmp")    # the file a killed run leaves beside the copy


def path() -> Path:
    """Where the copy lives."""
    return config.paths().etc / "enterprise" / NAME


def _rewritten(body: bytes) -> bytes:
    """The certificate in a PEM block's `body`, written anew from its DER: bytes after it inside the block are dropped.
    ValueError unless it loads as a certificate."""
    raw = base64.b64decode(b"".join(body.split()), validate=True)
    if len(raw) < 2 or raw[0] != 0x30:    # a certificate is one DER SEQUENCE
        raise ValueError("not a certificate")
    head, length = 2, raw[1]              # the SEQUENCE's header length and content length
    if length & 0x80:
        head += length & 0x7F
        length = int.from_bytes(raw[2:head], "big")
    der = raw[:head + length]
    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=der)
    return ssl.DER_cert_to_PEM_cert(der).encode("ascii")


def certificates(data: bytes) -> bytes:
    """The certificates in `data`, in order, as PEM written from their parsed form; the text around them, a revocation
    list and other blocks are left out. ValueError when it holds a private key, an unfinished block, a certificate that
    cannot be read, or none."""
    labels = _LABEL.findall(data)
    if any(b"PRIVATE KEY" in label for label in labels):
        raise ValueError("it holds a private key: leave only the certificates in it")
    blocks = _BLOCK.findall(data)
    taken = [body for label, body in blocks if label in _CERTIFICATE]    # the certificates' bodies
    if not taken or len(blocks) != len(labels):
        raise ValueError("it holds no complete PEM certificate")
    try:
        return b"".join(_rewritten(body) for body in taken)
    except (ssl.SSLError, ValueError) as exc:
        raise ValueError("a certificate in it cannot be read") from exc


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


def _clear_leftovers(dfd: int) -> None:
    """Remove the temporary files of killed runs; one a running apply still holds locked stays."""
    import fcntl
    reader = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=dfd)    # `dfd` only searches
    try:
        names = safe_fs.listdir_fd(reader)
    finally:
        os.close(reader)
    for name in names:
        if not _LEFTOVER.fullmatch(name):
            continue
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.unlink(name, dir_fd=dfd)
        except OSError:
            pass
        finally:
            os.close(fd)


def _write(target: Path, data: bytes) -> None:
    """Put `data` at `target`, whole: a new file renamed over the old one, never through a link."""
    tmp_name = f".{NAME}.{secrets.token_hex(6)}.tmp"
    if not safe_fs.supported():        # no descriptor-relative calls (Windows): there is no remote install there
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return
    import fcntl
    dfd = safe_fs.open_dir_of(target.parent, create=True)
    try:
        _clear_leftovers(dfd)
        fd = safe_fs.open_file(dfd, tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, where=target.parent / tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)    # held until the rename: not a leftover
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
                if st is not None and stat.S_ISDIR(st.st_mode):
                    raise IsADirectoryError(f"{target} is a folder: remove it")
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


def _failed(what: str, exc: OSError) -> RoleCheckError:
    """The refusal for a copy that could not be written or removed: apply prints it as its FAIL line."""
    return RoleCheckError(f"the copy of the database server's CA certificate ({path()}) could not be {what}: {exc}",
                          check="server_ca")


def sync(source: str) -> None:
    """Make the copy from the owner's file `source`. RoleCheckError when the file cannot be read or used, or the copy
    cannot be written; an old copy is then left as it was."""
    try:
        data = certificates(_read(Path(source)))
    except (OSError, ValueError) as exc:
        raise RoleCheckError(f"the database server's CA file {source!r} cannot be used: {exc}",
                             check="server_ca") from exc
    try:
        _write(path(), data)
    except OSError as exc:
        raise _failed("written", exc) from exc


def remove() -> None:
    """A local database has no server CA."""
    try:
        safe_fs.unlink(path(), missing_ok=True)
    except OSError as exc:
        raise _failed("removed", exc) from exc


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
