"""Shared security, transport, and role constants for Spoolwarden core.

What lives here & how to extend:
    Centralized, dependency-free constants used across core and plugins:
    - ``FileMode``: POSIX permission bits for files and directories.
    - ``BodyLimit``: Maximum HTTP request/upload payload sizes in bytes.
    - ``Timeouts``: Bounded network and system-operation timeouts in seconds.
    - ``Role``: Canonical RBAC role names and rank ordering.

    Add new constants to the appropriate namespace class rather than scattering
    magic numbers across route handlers or helper operations.
"""

from __future__ import annotations

from enum import IntEnum
from types import MappingProxyType


class FileMode(IntEnum):
    """POSIX permission bits for Spoolwarden files and directories."""

    # Restrict secrets (tokens, keys, credentials) to the service owner only.
    SECRET_FILE = 0o600
    GROUP_READ_FILE = 0o640
    PUBLIC_FILE = 0o644
    PRIVATE_DIR = 0o700
    GROUP_DIR = 0o750
    PUBLIC_DIR = 0o755
    # Sticky bit prevents non-owners from unlinking/renaming others' files in shared dirs.
    SHARED_STICKY_DIR = 0o1777


class BodyLimit:
    """HTTP request and upload body size limits in bytes.

    Why: Enforcing explicit per-route ceilings prevents memory exhaustion from
    unbounded request bodies.
    """

    SMALL_JSON: int = 64 * 1024
    STANDARD_JSON: int = 256 * 1024
    MEDIUM_PAYLOAD: int = 512 * 1024
    LARGE_JSON: int = 1024 * 1024
    UPLOAD_DEFAULT: int = 4 * 1024 * 1024
    UPLOAD_LARGE: int = 16 * 1024 * 1024
    BACKUP_MAX: int = 256 * 1024 * 1024


class Timeouts:
    """Bounded timeouts in seconds for local IPC, HTTP, and system operations."""

    LOCAL_FAST: float = 2.0
    HTTP_SHORT: float = 5.0
    HTTP_DEFAULT: float = 10.0
    HTTP_MEDIUM: float = 15.0
    HTTP_LONG: float = 30.0
    SYSTEM_OP: float = 60.0
    BACKUP_RESTORE: float = 180.0


class Role:
    """Canonical RBAC role identifiers and privilege rank ordering."""

    ADMINISTRATOR: str = "administrator"
    OPERATOR: str = "operator"
    VIEWER: str = "viewer"
    SYNC: str = "sync"

    ALL_ROLES: tuple[str, ...] = (ADMINISTRATOR, OPERATOR, VIEWER, SYNC)
    ROLE_RANK: MappingProxyType[str, int] = MappingProxyType(
        {
            VIEWER: 1,
            SYNC: 1,
            OPERATOR: 2,
            ADMINISTRATOR: 3,
        }
    )
