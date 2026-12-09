"""Linux: the systemd *user* timer that runs `spoolwarden-sync run --quiet` every 10 minutes (Windows: the
scheduled task the installer registers).

spoolwarden-sync.timer starts spoolwarden-sync.service 2 minutes after boot (at once when the user's session
starts later than that) and then 10 minutes after each run; Persistent=true. The service is Type=oneshot. Both
units live in $XDG_CONFIG_HOME/systemd/user (else ~/.config/systemd/user) and are handled with `systemctl --user`,
so no root is needed; Persistent=true makes systemd keep a stamp file in $XDG_DATA_HOME/systemd/timers, which
uninstall removes too. The user manager runs only while the user is logged in; lingering (runs while logged
out) is never turned on here, only explained.
"""
import subprocess
from pathlib import Path
from typing import Callable, Mapping

NAME = "spoolwarden-sync"  # the units' name
SERVICE = f"{NAME}.service"  # the oneshot unit that runs one sync
TIMER = f"{NAME}.timer"  # the timer that starts SERVICE every 10 minutes
OLD_NAME = "filament-kit-sync"  # the units' name before the rename: removed when the new ones go in
OLD_UNITS = (f"{OLD_NAME}.timer", f"{OLD_NAME}.service")  # the old timer first, so it stops before its service goes
LINGER_NOTE = ("The sync runs while you are logged in. To have it run while you are logged out too, run "
               "'loginctl enable-linger' once (not turned on by this install).")


def units_dir(env: Mapping[str, str]) -> Path:
    xdg = env.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else Path(env.get("HOME") or Path.home()) / ".config") / "systemd" / "user"


def stamp_file(env: Mapping[str, str], timer: str = TIMER) -> Path:
    """Where systemd keeps the Persistent=true stamp of a user timer (this one unless `timer` names another)."""
    data = env.get("XDG_DATA_HOME")
    base = Path(data) if data else Path(env.get("HOME") or Path.home()) / ".local" / "share"
    return base / "systemd" / "timers" / f"stamp-{timer}"


def _remove_old_units(units: Path, systemctl: Callable[..., tuple[int, str]], stamp: Path | None = None) -> bool:
    """Stop, disable and delete the units of a release from before the rename, if they are there; True if they were."""
    if not any((units / unit).exists() for unit in OLD_UNITS):
        return False
    systemctl("disable", "--now", OLD_UNITS[0])
    systemctl("stop", OLD_UNITS[1])
    for unit in OLD_UNITS:
        (units / unit).unlink(missing_ok=True)
    if stamp is not None:
        stamp.unlink(missing_ok=True)
    return True


def _escape(s: str) -> str:
    """\\, " and % (specifiers) escaped for a double-quoted systemd word."""
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def _quote(path: Path) -> str:
    """A systemd command line word: double-quoted, with % (specifiers), $ (variables), \\ and " escaped."""
    s = _escape(Path(path).as_posix()).replace("$", "$$")
    return f'"{s}"'


# The sync's folders follow these; the user manager may not have the installing shell's values, so the
# service gets them (else `run` would look for the token in ~/.local/share while `pair` wrote it elsewhere).
XDG_VARS = ("XDG_DATA_HOME", "XDG_CONFIG_HOME")


def service_text(exe: Path, env: Mapping[str, str] | None = None) -> str:
    """`env`: the installing shell's environment; its non-empty XDG_DATA_HOME / XDG_CONFIG_HOME go into the unit."""
    lines = "".join(f'Environment="{v}={_escape(env[v])}"\n' for v in XDG_VARS if env and env.get(v))
    return ("[Unit]\n"
            "Description=Spoolwarden Slicer Sync: Bambu Studio and Orca Slicer filament presets\n"
            "\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"{lines}"
            f"ExecStart={_quote(exe)} run --quiet\n")


def timer_text() -> str:
    return ("[Unit]\n"
            "Description=Run Spoolwarden Slicer Sync every 10 minutes\n"
            "\n"
            "[Timer]\n"
            "OnBootSec=2min\n"
            "OnUnitActiveSec=10min\n"
            "Persistent=true\n"
            f"Unit={SERVICE}\n"
            "\n"
            "[Install]\n"
            "WantedBy=timers.target\n")


def systemctl_user(*args: str) -> tuple[int, str]:
    """`systemctl --user <args>`: (exit code, stderr + stdout)."""
    try:
        r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    return r.returncode, (r.stderr + r.stdout).strip()


def manager_env(systemctl: Callable[..., tuple[int, str]] = systemctl_user) -> dict[str, str] | None:
    """The user manager's environment (`systemctl --user show-environment`), None when it cannot be asked."""
    rc, out = systemctl("show-environment")
    if rc != 0:
        return None
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def install(units: Path, exe: Path, *, env: Mapping[str, str] | None = None,
            old_stamp: Path | None = None, systemctl: Callable[..., tuple[int, str]] = systemctl_user,
            echo: Callable[[str], None] = print) -> int:
    """Write both units and enable + start the timer. The units stay written when systemctl fails.
    `env`: the installing shell's environment (its XDG folders go into the service).
    The units of a release from before the rename, and `old_stamp` (their timer's stamp; default: the one under
    `env`'s data folder), are removed only once the new timer is on: a failed systemctl leaves the old timer running."""
    units.mkdir(parents=True, exist_ok=True)
    if old_stamp is None and env is not None:
        old_stamp = stamp_file(env, OLD_UNITS[0])
    (units / SERVICE).write_text(service_text(exe, env), encoding="utf-8", newline="\n")
    (units / TIMER).write_text(timer_text(), encoding="utf-8", newline="\n")
    for args in (("daemon-reload",), ("enable", "--now", TIMER)):
        rc, out = systemctl(*args)
        if rc != 0:
            echo(f"Wrote {units / TIMER}, but 'systemctl --user {' '.join(args)}' failed: {out}")
            echo(f"Run '{NAME} install-timer' again from a desktop or SSH session of this user.")
            return 1
    if _remove_old_units(units, systemctl, old_stamp):
        systemctl("daemon-reload")
    echo(f"The sync timer is on: {TIMER} runs '{exe} run --quiet' every 10 minutes.")
    echo(LINGER_NOTE)
    return 0


def uninstall(units: Path, *, stamp: Path | None = None, systemctl: Callable[..., tuple[int, str]] = systemctl_user,
              echo: Callable[[str], None] = print) -> int:
    """Stop and disable the timer, remove both units (and the timer's stamp file). Nothing there is fine."""
    rc, out = systemctl("disable", "--now", TIMER)
    if rc != 0 and (units / TIMER).exists():
        echo(f"warning: 'systemctl --user disable --now {TIMER}' failed: {out}")
    for unit in (TIMER, SERVICE):
        (units / unit).unlink(missing_ok=True)
    if stamp is not None:
        stamp.unlink(missing_ok=True)
    _remove_old_units(units, systemctl, stamp.with_name(f"stamp-{OLD_UNITS[0]}") if stamp is not None else None)
    systemctl("daemon-reload")
    echo(f"The sync timer is off and its units are removed from {units}.")
    return 0
