"""The restore's questions of the database, for a root process that may not become the superuser's account: the setup
page's helper. Its unit keeps only the rights over files, so it cannot connect by peer authentication. Each question
is put to a short unit of its own, which may change its account and read, and may write nothing."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
from typing import Any

from .... import datastore_mode as dm

log = logging.getLogger("spoolwarden.restore")    # the restore's lines in the journal

ARGUMENT = "restore-ask"    # the helper entry point's word for one question
HELD = "held"               # question: what is unfinished (datastore_mode.restore_held_text)
NAMES = "names"             # question: are the database names a new restore takes free; its argument, the database
ASK_LIMIT_S = 40            # the unit is ended after this long; the helper's own unit ends after two minutes
UNIT_PROPERTIES = (         # the question's unit: the change of account and reading, nothing to write, no network
    "CapabilityBoundingSet=CAP_SETUID CAP_SETGID CAP_DAC_READ_SEARCH", "NoNewPrivileges=yes",
    "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes", "PrivateDevices=yes", "PrivateNetwork=yes",
    "IPAddressDeny=any", "RestrictAddressFamilies=AF_UNIX", "ProtectKernelTunables=yes", "ProtectKernelModules=yes",
    "ProtectKernelLogs=yes", "ProtectControlGroups=yes", "RestrictNamespaces=yes", "RestrictSUIDSGID=yes",
    "RestrictRealtime=yes", "LockPersonality=yes", "MemoryDenyWriteExecute=yes", "SystemCallArchitectures=native",
    "SystemCallFilter=@system-service", "UMask=0077", f"RuntimeMaxSec={ASK_LIMIT_S}")
_UNASKED = "from this page: run `sudo spoolwarden datastore verify`"    # the end of what is said without an answer
_answering = False          # set in the question's own unit, which never starts another


def can_ask_here() -> bool:
    """False only for root without the right to change its account; every other failure is left to the question."""
    if os.name == "nt" or os.geteuid() != 0:
        return True
    from . import command

    try:
        with command._as_superuser_account():
            pass
    except PermissionError:
        return False
    except (KeyError, OSError):     # no such account: the question itself says so
        return True
    return True


def ask(question: str, *args: str) -> dict[str, Any] | None:
    """The answer of the question's unit; None when it could not be asked."""
    if _answering:
        return None
    run = ["systemd-run", "--pipe", "--wait", "--collect", "--quiet",
           *(f"--property={p}" for p in UNIT_PROPERTIES),
           sys.executable, "-I", "-m", "spoolwarden.helper", ARGUMENT, question, *args]
    try:
        done = subprocess.run(run, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=ASK_LIMIT_S + 5, check=False)
        if done.returncode == 0:
            return json.loads(done.stdout.strip().splitlines()[-1])
        log.warning("restore: the question %s was not answered (exit %d)", question, done.returncode)
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError) as e:
        log.warning("restore: the question %s could not be asked (%s)", question, type(e).__name__)
    return None


def held_text(traces: bool) -> str:
    """restore_held_text, asked of the unit. Without an answer it holds, and says only what is known here."""
    found = ask(HELD)
    if found is not None:
        return found["held"]
    if traces:
        return f"{dm.REASONS[dm.RESTORE_INTERRUPTED]} Which word goes on cannot be asked {_UNASKED}"
    return f"Whether a database restore is unfinished cannot be asked {_UNASKED}"


def answer(argv: list[str]) -> int:
    """In the question's unit: one question, its answer as one JSON line."""
    global _answering
    from . import bound_run, command
    from .journal import Refused

    _answering = True
    out, sys.stdout = sys.stdout, sys.stderr     # the answer is the only line on the output
    try:
        if argv == [HELD]:
            found = {"held": dm.restore_held_text()}
        elif len(argv) == 2 and argv[0] == NAMES:
            found = {"code": "", "message": ""}
            try:
                with contextlib.closing(command.connect("postgres", True)) as admin:
                    bound_run.refuse_taken_names(admin, argv[1])
            except Refused as e:
                found = {"code": e.code, "message": e.message}
        else:
            return 2
    finally:
        sys.stdout = out
    print(json.dumps(found), flush=True)
    return 0
