#!/usr/bin/env python3
"""Spoolwarden printer pack: compare the sliced filament with the active spool (print start).

Run by Klipper (RUN_SHELL_COMMAND CMD=fk_spool_check) from _SW_SPOOL_CHECK. Klipper waits for this script, so it
only reads and prints. In cancel mode it starts a detached copy of itself (`--cancel MSG`) that, once the start macro
has released the gcode queue, posts the mismatch message and then asks Moonraker to cancel the print
(/printer/print/cancel), checking each reply; a failure is logged to printer_data/logs/fk_spool_check.log. Only
characters in SAFE ever reach gcode: spool names are reduced to them. Python 3.9+, standard library only.

usage: fk_spool_check.py MODE TYPE [VENDOR]
  MODE    warn | cancel  (cancel only acts on a confirmed mismatch)
  TYPE    sliced filament type, e.g. PETG ('_' for spaces and other characters; '_' alone = none)
  VENDOR  sliced filament vendor, the same way; empty or Generic skips it
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

MOONRAKER = "http://localhost:7125"
MOONRAKER = os.environ.get("SPOOLWARDEN_PACK_MOONRAKER") or os.environ.get("FK_PACK_MOONRAKER", MOONRAKER)  # new name, then old
SAFE = re.compile(r"[^A-Za-z0-9 .,:()+/_-]")     # what a gcode message may hold (no quote, ; # * { } or newline)
LOG = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
                   "logs", "fk_spool_check.log")   # <printer_data>/config/filament-kit/scripts/this -> <printer_data>/logs
HTTP_TIMEOUT_S = 3
POST_TIMEOUT_S = 120
CANCEL_TRIES = 3
CANCEL_WAIT_S = 5.0
DEFAULT_SAFE_LIMIT = 200
PRINT_SAFE_LIMIT = 400


def get_json(url):
    with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT_S) as resp:
        return json.load(resp)


def inventory_url():
    """Moonraker's own [spoolman] server (so this always asks the inventory that Moonraker reports to)."""
    cfg = get_json(MOONRAKER + "/server/config")["result"]["config"]
    return cfg["spoolman"]["server"].rstrip("/")


def norm(text):
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def same(sliced, loaded):
    a, b = norm(sliced), norm(loaded)
    if not a or not b:
        return False
    return a == b or a in b or b in a


def safe(text, limit=DEFAULT_SAFE_LIMIT):
    """`text` with every character a gcode message may not hold turned into '_' (and at most `limit` long)."""
    return SAFE.sub("_", str(text or ""))[:limit]


def log(msg):
    try:
        with open(LOG, "a") as f:
            f.write("{} {}\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def post_json(path, body, timeout=POST_TIMEOUT_S):
    req = urllib.request.Request(MOONRAKER + path, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def start_cancel(msg):
    """The detached `--cancel` copy: Klipper is waiting for this process, so the requests must outlive it."""
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "--cancel", safe(msg)],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def cancel(msg, tries=CANCEL_TRIES, wait=CANCEL_WAIT_S):
    """Post the message, then cancel through Moonraker; every reply is checked, failures are logged."""
    try:
        post_json("/printer/gcode/script", {"script": '_SW_SPOOL_MISMATCH MSG="{}"'.format(safe(msg))})
    except Exception as exc:  # noqa: BLE001 - the cancel matters more than the message
        log("mismatch message not shown: {}".format(exc))
    for n in range(tries):
        try:
            if post_json("/printer/print/cancel", {}).get("result") == "ok":
                log("print cancelled: " + safe(msg))
                return 0
            log("cancel: unexpected reply")
        except Exception as exc:  # noqa: BLE001 - HTTPError (no print, Klipper busy), URLError ...
            log("cancel failed (try {}): {}".format(n + 1, exc))
        time.sleep(wait)
    return 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--cancel"]:
        return cancel(argv[1] if len(argv) > 1 else "Spool mismatch")
    mode = argv[0] if argv else "warn"
    sliced_type = (argv[1] if len(argv) > 1 else "").replace("_", " ").strip()
    sliced_vendor = (argv[2] if len(argv) > 2 else "").replace("_", " ").strip()
    if norm(sliced_vendor) == "generic":
        sliced_vendor = ""

    try:
        spool_id = get_json(MOONRAKER + "/server/spoolman/spool_id")["result"]["spool_id"]
    except Exception as exc:
        print("!! Spool check unknown - Moonraker spool lookup failed ({}), skipped".format(exc))
        return 0
    if not spool_id:
        print("!! Spool check unknown - no active spool, so this print's filament will not be tracked. "
              "Scan the spool tag or run SET_ACTIVE_SPOOL ID=n.")
        return 0
    try:
        spool = get_json("{}/api/v1/spool/{}".format(inventory_url(), spool_id))
    except Exception as exc:
        print("!! Spool check unknown - inventory lookup for spool {} failed ({}), skipped".format(spool_id, exc))
        return 0
    spool = spool if isinstance(spool, dict) else {}
    filament = spool.get("filament") if isinstance(spool.get("filament"), dict) else {}
    vendor = filament.get("vendor")
    material = filament.get("material")
    loaded_type = material if isinstance(material, str) else ""     # a number or list says nothing usable
    name = vendor.get("name") if isinstance(vendor, dict) else vendor
    loaded_vendor = name if isinstance(name, str) else ""
    loaded = "spool {}: {} {} {}".format(spool_id, loaded_vendor, loaded_type, filament.get("name") or "").strip()

    problems = []
    unknown = []   # what the spool record does not say, so it cannot be compared (never reported as OK)
    if not filament:
        unknown.append("filament")
    if sliced_type and not norm(loaded_type):      # blank or placeholder text ("-", " ") says nothing either
        unknown.append("type")
    elif sliced_type and not same(sliced_type, loaded_type):
        problems.append("type {} vs {}".format(sliced_type, loaded_type))
    if sliced_vendor and not norm(loaded_vendor):
        unknown.append("vendor")
    elif sliced_vendor and not same(sliced_vendor, loaded_vendor):
        problems.append("vendor {} vs {}".format(sliced_vendor, loaded_vendor))
    if not problems and unknown:
        print("!! " + safe("Spool check unknown - the {} of spool {} is not recorded, so it was not compared "
                           "with the sliced filament".format(" and ".join(unknown), spool_id), PRINT_SAFE_LIMIT))
        return 0
    if not problems:
        print("Spool check OK - " + loaded)
        return 0
    msg = "Spool mismatch ({}) - sliced for {} {}, loaded {}".format(
        ", ".join(problems), sliced_vendor, sliced_type, loaded)
    print("!! " + safe(msg, PRINT_SAFE_LIMIT))
    if mode == "cancel":
        print("!! Cancelling the print (spool check mode cancel)")
        start_cancel(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
