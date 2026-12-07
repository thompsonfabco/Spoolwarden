"""Manual (load-by-load) printer slot-mapping session helpers."""
from __future__ import annotations

import queue
import signal
import sys
import threading
import time

from .. import hostlayout, output
from ..bridge import registry
from .common import MANUAL_POLL, SHARE_WAIT, _err_line


def _printer_name(serial: str) -> str:
    p = registry.load().get(serial)
    return registry.display_name(p) if p else serial


def _stdin_lines():
    q: queue.Queue = queue.Queue()

    def read():
        for line in sys.stdin:
            q.put(line)
        q.put(None)

    threading.Thread(target=read, daemon=True, name="manual-map-input").start()
    return q


def _manual_status(q: dict) -> str:
    st = q.get("status")
    if st == "confirmed":
        nozzle = f", {q['nozzle']} nozzle" if q.get("nozzle") else ""
        return f"{output.state('confirmed')} ({q.get('reported_label')}{nozzle})"
    if st == "by_hand":
        return f"{output.state('entered by hand')} ({q.get('reported_label')})"
    if st == "skipped":
        return output.state("skipped")
    return str(st)


def _manual_prompt(v: dict) -> tuple[list[str], bool] | None:
    st = v.get("step")
    if not st:
        return None
    label = st["position"]["label"]
    sep = output.sym("sep")
    if st.get("seen") and st.get("ask"):
        nozzle = v.get("dual_nozzle") and not st["seen"].get("nozzle_reported")
        return (
            [
                st["ask"],
                f"  y{' right or y left' if nozzle else ''} yes{sep}a slot (e.g. {label}{' left' if nozzle else ''}) I loaded that one{sep}s skip {label}{sep}q stop",
            ],
            True,
        )
    if not v.get("reports_loads"):
        lines = [st["say"]]
        lines += [f"  {i}  {c['label']}" for i, c in enumerate(v.get("choices") or [], 1)]
        lines.append(f"  a number{sep}s skip {label}{sep}q stop")
        return lines, True
    return [st["say"], f"  s skip {label}{sep}q stop"], False


def _manual_answer(v: dict, line: str) -> tuple[str, dict] | str:
    st = v.get("step")
    words = line.strip().split()
    if not words:
        return ""
    if words[0].lower() in ("q", "quit", "stop"):
        return "stop", {}
    if words[0] == "?":
        return "y yes, or the slot you loaded (e.g. A2); s skips it, q stops, Ctrl-C leaves at once"
    if not st:
        return "nothing is being asked now"
    pos = st["position"]
    if words[0].lower() in ("s", "skip"):
        return "skip", {"position": pos["id"]}
    seen = st.get("seen")
    if seen and st.get("ask"):
        nozzle = seen.get("nozzle") if seen.get("nozzle_reported") else None
        if v.get("dual_nozzle") and not seen.get("nozzle_reported"):
            if len(words) < 2 or words[1].lower() not in ("left", "right"):
                return "say which nozzle too: right or left"
            nozzle = words[1].lower()
        if words[0].lower() in ("y", "yes"):
            target = pos["id"]
        else:
            target = next((q["id"] for q in v.get("positions") or [] if q["label"].lower() == words[0].lower()), None)
            if target is None:
                return f"no position {words[0]} on this printer"
        return "confirm", {"position": target, "reported": seen.get("reported"), "nozzle": nozzle}
    if not v.get("reports_loads"):
        choices = v.get("choices") or []
        if words[0].isdigit() and 1 <= int(words[0]) <= len(choices):
            return "confirm", {"position": pos["id"], "reported": choices[int(words[0]) - 1]["reported"], "by_hand": True}
        return f"type a number from 1 to {len(choices)}, s or q"
    return "the printer has not reported a new load yet; load it, or s skips, q stops"


def _manual_done(v: dict) -> str:
    got = [q.get("status") for q in v.get("positions") or []]
    parts = [
        f"{n} {word}"
        for word, n in (("confirmed", got.count("confirmed")), ("entered by hand", got.count("by_hand")), ("skipped", got.count("skipped")))
        if n
    ]
    pending = len(got) - len([g for g in got if g in ("confirmed", "by_hand", "skipped")])
    if pending:
        parts.append(f"{pending} not asked")
    return ("Stopped: " if pending else "Done: ") + (", ".join(parts) or "nothing mapped") + "."


def _manual_map_step(api, base: str, v: dict, lines, stopped: list, state: dict, waiting) -> tuple[dict, bool]:
    if stopped:
        try:
            v = api.post(base + "/stop", {"session": v.get("session")})
        except Exception:  # noqa: BLE001
            pass
        return v, True
    asked = _manual_prompt(v)
    text = "\n".join(asked[0]) if asked else None
    if text and text != state["said"]:
        print(text, flush=True)
        if asked[1]:
            if state["held"] is None:
                state["held"] = waiting.paused()
                state["held"].__enter__()
            print("Answer: ", end="", flush=True)
        state["said"] = text
    line = None
    if not state["done_input"]:
        try:
            line = lines.get(timeout=MANUAL_POLL)
        except queue.Empty:
            line = ""
        if line is None:
            state["done_input"], line = True, "q"
    else:
        time.sleep(MANUAL_POLL)
    if line:
        ans = _manual_answer(v, line)
        if isinstance(ans, str):
            if ans:
                print(f"  {ans}", flush=True)
            return v, False
        step, body = ans
        v = api.post(f"{base}/{step}", {"session": v.get("session"), **body})
        state["said"] = None
        if state["held"] is not None:
            state["held"].__exit__(None, None, None)
            state["held"] = None
    else:
        v = api.get(base)
    return v, False


def _manual_offer_report(api, base: str, lines) -> None:
    from ..web.slots import SlotError

    print("Share this map in a printer report, so other owners of this model benefit?\nNothing is sent unless you choose to. [y/N]", flush=True)
    try:
        answer = lines.get(timeout=SHARE_WAIT)
    except queue.Empty:
        answer = None
    if answer is None:
        print("No answer; the setup page and the apps ask again.")
        return
    try:
        r = api.post(base + "/offer", {"share": answer.strip().lower() in ("y", "yes")})
        print(r.get("message", ""))
    except SlotError as e:
        print(f"  {e}")


def _manual_map_via_server(api, serial: str, lines=None, *, on_stop=None, restore=None) -> int:
    from ..web.slots import SlotError
    from . import printer_map

    if not hasattr(api, "post"):
        _err_line("map by loading filament needs the running kit server.\nfix: sudo systemctl start "
                      + hostlayout.HUB_UNIT.removesuffix(".service"))
        return output.HUB_DOWN
    if on_stop is None:
        on_stop = printer_map._on_stop_signals
    if restore is None:
        restore = printer_map._restore_signals
    base = f"/api/printers/{serial}/manual-map"
    try:
        v = api.post(base + "/start", {})
    except SlotError as e:
        _err_line(str(e))
        return 1
    print(f"Map by loading filament: {_printer_name(serial)}\nLoad each slot to the nozzle when asked. Nothing is sent to the printer.\n", flush=True)
    lines = lines if lines is not None else _stdin_lines()
    state = {"said": None, "done_input": False, "held": None}
    stopped: list = []
    waiting = output.wait("Waiting for the printer to report a change…")
    waiting.__enter__()
    old = on_stop(lambda signum, _frame: stopped.append(signum)) if on_stop else {}
    try:
        while v.get("open"):
            try:
                v, brk = _manual_map_step(api, base, v, lines, stopped, state, waiting)
                if brk:
                    break
            except SlotError as e:
                print(f"  {e}", flush=True)
                state["said"] = None
                try:
                    v = api.get(base)
                except SlotError as e2:
                    _err_line(str(e2))
                    return 1
    finally:
        if restore:
            restore(old)
        if state["held"] is not None:
            state["held"].__exit__(None, None, None)
        waiting.__exit__(None, None, None)
    print()
    print(_manual_done(v))
    for q in v.get("positions") or []:
        print(f"  {q['label']}  {_manual_status(q)}")
    if "Not mapped" in (v.get("summary") or ""):
        print(v["summary"])
    if v.get("offer_report") and not stopped and not state["done_input"]:
        _manual_offer_report(api, base, lines)
    if stopped:
        return 130 if stopped[0] == getattr(signal, "SIGINT", None) else 1
    return 1 if state["done_input"] else 0
