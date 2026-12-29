"""The intake flow on the button panel (the owner's spec, 2026-11-06): red = cancel, yellow = advance, long yellow =
save. Ported from filament-ops' intake_station.py (panel sync 5).

idle -> (tag) lookup -> camera (new tag) -> (yellow) recognising -> weigh -> (yellow) ready -> (long yellow) saving
-> done. A linked tag skips the camera (lookup -> weigh). "phone": the server or its AI can't help, use the phone app.

The kit server does the thinking, statelessly (spoolwarden/station_flow.py on the server): `server_api.ServerApi`
looks the tag up, recognises the photo (Claude) and saves; every answer carries `display`, ready-made
OLED lines. The station keeps the flow: which step, the spool or recognised filament, the photo and the taken weight.
A sequence number drops any server answer that comes back after red or a new scan.

Timeouts: any step goes back to idle after STATION_FLOW_TIMEOUT (600 s) with no progress, and done after
DONE_SECONDS; a recognition waits up to STATION_RECOGNISE_TIMEOUT (90 s).
"""
from __future__ import annotations

import logging
import os
import socket
import threading
import time
import unicodedata

from . import beep, camera, scale, server_api, speech, waiting
from . import state as st

log = logging.getLogger("intake-station")

# Lamps (yellow = Hold, red = Discard), modes 0 off, 1 on, 2 blink, 3 three blinks, 4 rapid blink
STEP_LAMPS = {"pairing": (2, 0), "idle": (0, 0), "lookup": (4, 0), "camera": (2, 0), "recognising": (4, 1), "weigh": (2, 1),
              "ready": (1, 1), "saving": (4, 0), "done": (3, 0), "phone": (0, 1)}
LAMP_CHOICES = ("off", "yellow", "red", "both")  # what the station's page offers for a step (settings.py)
DONE_SECONDS = 10  # done -> idle
IDLE_MSG_SECONDS = 4  # transient idle messages auto-clear
TITLE_WIDTH, LINE_WIDTH = 16, 21  # the OLED's title row (bold) and body rows (6x10 font)

flow = st.flow
OLDER_HUB_SAID = "This Hub is older. Look at the spool list first, then hold red and scan the tag again."  # spoken
_last_scale_snap = None


def ascii_text(text, width=LINE_WIDTH):
    """The panel's fonts are Latin-1 and its lines 21 characters: plain ASCII, cut to width with ellipsis."""
    s = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    if len(s) <= width:
        return s
    return (s[:width - 3] + "...") if width > 3 else s[:width]


# ---- the kit server: one ServerApi, built again when `spoolwarden station pair` rewrites the pairing files -------

_api: dict = {"key": None, "api": None}


def _mtime(path):
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def api() -> server_api.ServerApi:
    key = (_mtime(server_api.server_file()), _mtime(server_api.token_file()))
    if _api["api"] is None or _api["key"] != key:
        _api.update(key=key, api=server_api.ServerApi(timeout=st.settings["recognise_timeout"]))
    return _api["api"]


def spawn(fn, *args):
    """Run a server call off the reader / panel thread (tests run it inline)."""
    threading.Thread(target=fn, args=args, daemon=True).start()


# ---- the steps -----------------------------------------------------------------------------------------------------

def go(step, seq=None, **kw):
    """Move the flow to step (only if it is still on attempt seq, when given: a red press or a new tag since then
    drops the late result). Returns False if dropped."""
    with st.lock:
        if seq is not None and seq != flow["seq"]:
            return False
        flow.update(step=step, at=time.time(), message=kw.pop("message", ""), **kw)
    st.panel_dirty.set()
    return True


def computer_scale() -> bool:
    """The computer has a scale: it has sent a reading, or its USB device is there (a DYMO asleep sends nothing)."""
    with st.lock:
        seen = st.state["scale"] is not None
    return seen or scale.find_scale() is not None


def has_scale(computer) -> bool:
    """Is there a scale at all: the computer's (`computer`, from computer_scale), else the panel's, which the panel
    service keeps in st.state["panel_scale"] ({"grams", "status", "unit"} as "scale", or None) while a panel sends `W`
    lines. The computer's scale wins when both exist."""
    return computer or st.state.get("panel_scale") is not None


def scale_reading(computer):
    """The reading of the scale in use (see has_scale), or None (callers hold the lock)."""
    return st.state["scale"] if computer else st.state.get("panel_scale")


def weight_now(computer):
    """The scale's reading if it is a settled spool (stable, over min_grams), else None (callers hold the lock)."""
    sc = scale_reading(computer)
    return sc["grams"] if sc and sc["status"] == "stable" and sc["grams"] >= st.settings.get("min_grams", st.MIN_GRAMS) else None


def on_tag(nfc_id):
    """A tap, in any step: start over with this tag and ask the server about it."""
    with st.lock:
        flow["seq"] += 1
        seq = flow["seq"]
        st.state.update(tag=nfc_id, tag_at=time.time(), held=None, held_at=None, photo=None, photo_at=None, photos=[])
        flow.update(spool=None, filament=None, display=[], returning=False, keyed=False, waiting=None, older=False)
    log.info("tag %s", nfc_id)
    beep.beep("scan")
    go("lookup")
    spawn(lookup, seq, nfc_id)


def lookup(seq, nfc_id):
    """Is the tag on a spool already? Known: straight to weighing. New: show the spool to the camera."""
    client = api()
    status, r = client.tag_lookup(nfc_id)
    d = r.get("display") or []
    left = waiting.load(client, nfc_id)  # a save of this tag that never got its answer
    if left and status == 200:
        if not r.get("known"):
            offer_again(seq, left, r.get("save_replay_v1") is True, "save_replay_v1" not in r)
            return
        waiting.drop(client, left)      # the tag has its spool, so that save is over
    with st.lock:
        if seq == flow["seq"]:
            flow["keyed"] = r.get("save_replay_v1") is True
    if status == 200 and r.get("known"):
        sp = r.get("spool") or {}
        back = sp.get("checked_out") is True  # an older Hub sends no `checked_out`: the plain flow
        if back:  # the Hub's display is [name, "Home: <home>"]; built from the spool when it is missing
            d = d[:2] if len(d) >= 2 else [sp.get("name") or "", "Home: " + (sp.get("home") or "not recorded")]
        if go("weigh", seq, spool=sp, display=d, returning=back):
            speech.say("Checked out spool. Press yellow to weigh it, or hold yellow to skip weighing." if back
                       else "Known spool. Put it on the scale.")
    elif status == 200 and not has_scale(computer_scale()):  # nothing could weigh a new spool: the phone can
        if go("phone", seq, display=["No scale here"]):
            speech.say("No scale here. Use the phone.")
    elif status == 200:
        if go("camera", seq, display=[]):
            speech.say("New tag. Show the spool to the camera and press yellow to take a photo, or hold yellow to recognise.")
    elif go("phone", seq, display=d):
        speech.say("The server can't help. Use the phone.")


def offer_again(seq, left, keyed, older):
    """The last save of this tag has no answer: the next long press sends the very same one again. An older Hub would
    refuse it, so there it is not offered."""
    with st.lock:
        if seq != flow["seq"]:
            return
        st.state["held"] = left["gross_g"]
        # keyed: an older Hub takes no id, so after a long red the next save goes without one
        flow.update(filament=left["filament"], waiting=left, keyed=keyed, older=older)
    if older:
        if go("ready", seq, message="Hold red, scan again"):
            speech.say(OLDER_HUB_SAID)
    elif go("ready", seq, message="Retry last save"):
        speech.say("The last save of this tag has no answer yet. Hold yellow to send it again.")


_capturing = threading.Lock()


def capture_photo(seq):
    """Take one spool photo and stay in camera so the user can add more or hold yellow to recognise."""
    if not _capturing.acquire(blocking=False):
        return
    try:
        with st.lock:
            if seq != flow["seq"] or flow["step"] != "camera":
                return
            full = len(st.state.get("photos") or []) >= st.MAX_STATION_PHOTOS
        if full:
            go("camera", seq, message=f"Max {st.MAX_STATION_PHOTOS} photos")
            beep.beep("nothing")
            speech.say("Maximum photos taken. Hold yellow to recognise.")
            return
        jpeg, err = camera.grab_photo()
        if not jpeg:
            with st.lock:
                if seq != flow["seq"] or flow["step"] != "camera":
                    return
                if err == "no camera":
                    flow.update(step="phone", at=time.time(), message="", display=["No camera"])
                else:
                    flow.update(step="camera", at=time.time(), message="Camera failed, retry")
            st.panel_dirty.set()
            beep.beep("nothing")
            speech.say("No camera." if err == "no camera" else "Camera failed. Try again.")
            return
        with st.lock:
            if seq != flow["seq"] or flow["step"] != "camera":
                return
            if not isinstance(st.state.get("photos"), list):
                st.state["photos"] = []
            st.state["photos"].append(jpeg)
            st.state["photo"] = jpeg
            st.state["photo_at"] = time.time()
            n = len(st.state["photos"])
            flow.update(step="camera", at=time.time(), message="")
        st.panel_dirty.set()
        beep.beep("hold")
        speech.say(f"Photo {n}. Press yellow for another, or hold yellow to recognise.")
    finally:
        _capturing.release()


def recognise(seq, nfc_id):
    """Picture(s) -> the server's recognition (Claude): the filament, or why not."""
    with st.lock:
        if seq != flow["seq"]:  # red or a new tag since yellow: nothing to recognise
            return
        photos = list(st.state.get("photos") or [])
    if not photos:
        with _capturing:
            jpeg, err = camera.grab_photo()
        if not jpeg:
            if err == "no camera":
                go("phone", seq, display=["No camera"])
            else:
                go("camera", seq, message="Camera failed, retry")
            beep.beep("nothing")
            speech.say("No camera." if err == "no camera" else "Camera failed. Try again.")
            return
        with st.lock:
            if seq != flow["seq"]:
                return
            st.state.update(photo=jpeg, photo_at=time.time(), photos=[jpeg])
            photos = [jpeg]
    status, r = api().recognize(photos, nfc_id)
    d = r.get("display") or []
    if status == 200:  # low confidence too: its "?" is in the display, and the save still goes through
        if go("weigh", seq, filament=r.get("item"), display=d):
            beep.beep("hold")
            # the server's `speak` (the material spelled for the voice); an older Hub sends none: the display lines
            said = r.get("speak") or " ".join(d[:2])
            speech.say((said + ". Put it on the scale, or hold red to reject.") if said
                       else "Recognised. Put it on the scale, or hold red to reject.")
    elif status == 409:  # no recognizer: ai_intake is off
        if go("phone", seq, display=d):
            speech.say("No recognition available. Use the phone.")
    else:
        with st.lock:
            if seq == flow["seq"]:
                st.state.update(photo=None, photo_at=None, photos=[])
        if go("camera", seq, message=d[0] if d else "No match, retry"):  # no match, failed, cap, unreachable
            beep.beep("nothing")
            speech.say("Not recognised. Try again.")


def save(seq):
    """The long press: the server updates the linked spool's weight, or adds the recognised one and links the tag."""
    with st.lock:
        if seq != flow["seq"]:  # red or a new tag since the long press: nothing to save
            return
        sp = flow["spool"] or {}
        body = {"uid": st.state["tag"], "gross_g": st.state["held"]}
        # the filament exactly as recognize gave it (its `item`); the server takes "filament" or "item"
        body.update({"spool_id": sp["id"]} if sp.get("id") else {"filament": flow["filament"]})
        back = bool(flow.get("returning"))
        if back:  # weigh it, then send it back
            body["return"] = True
        left, keyed = flow.get("waiting"), flow.get("keyed") and not sp.get("id")
    client = api()
    if left or keyed:
        try:
            body = left or waiting.keep(client, body)
        except OSError as e:
            log.warning("a save cannot be stored, so it is not sent: %s", e)
            if go("ready", seq, message="Station disk full?"):
                beep.beep("nothing")
                speech.say("The station cannot store the save. Nothing was sent.")
            return
        with st.lock:
            if seq == flow["seq"]:
                flow["waiting"] = body
    status, r = client.save(body)
    older = False  # the Hub does not know save ids, and this one must not be sent without its id
    if body.get("save_id"):
        if waiting.is_over(status, r):
            waiting.drop(client, body)
            with st.lock:
                if seq == flow["seq"]:
                    flow["waiting"] = None
        elif status in (400, 404) and "save_state" not in r:  # a Hub that does not know save ids: never without one
            older, r = True, {**r, "display": ["Hold red, scan again"]}
    d = r.get("display") or []
    if status == 200 and back:
        if go("done", seq, display=d or returned_display(sp, r)):
            beep.beep("hold")
            speech.say(returned_said(r, d))
    elif status == 200:
        if go("done", seq, display=d or ["Saved"]):
            beep.beep("hold")
            speech.say("Saved.")
    elif r.get("error") == "tag_not_linked" and r.get("spool_id"):
        # the spool was made, its tag not linked: keep it, so the next long press links that one (never a second)
        with st.lock:
            if seq == flow["seq"]:
                flow["spool"] = {**(flow["filament"] or {}), "id": r["spool_id"]}
        if go("ready", seq, message=d[0] if d else "Saved, not linked"):
            beep.beep("nothing")
            speech.say("Saved, but the tag is not linked. Hold yellow to try again.")
    elif go("ready", seq, message=why(r, "Save failed")):
        beep.beep("nothing")
        speech.say(OLDER_HUB_SAID if older else "Save failed.")


def why(r, default):
    """The Hub's sentence for a refusal: its first display line, else its message."""
    d = r.get("display") or []
    return d[0] if d else r.get("message") or default


def returned_display(sp, r):
    """The done screen when the Hub's answer carries no display: title, name, and the place when it names one."""
    where = r.get("location")
    return ["Returned", sp.get("name") or ""] + (["to " + where] if where else [])


def returned_said(r, d):
    """What the voice says after a return: the Hub's `speak`, else "Returned to <place>." from the answer's location (or
    its "to <place>" row); plain "Returned." when the answer names no place."""
    if r.get("speak"):
        return r["speak"]
    where = r.get("location") or next((x[3:] for x in d[1:3] if x.startswith("to ")), "")
    return f"Returned to {where}." if where else "Returned."


def send_back(seq):
    """The long press on a checked-out spool: return it without weighing."""
    with st.lock:
        if seq != flow["seq"]:
            return
        sp = flow["spool"] or {}
        uid = st.state["tag"]
    status, r = api().return_spool(uid, sp.get("id"))
    d = r.get("display") or []
    if status == 200:
        if go("done", seq, display=d or returned_display(sp, r)):
            beep.beep("hold")
            speech.say(returned_said(r, d))
    elif go("weigh", seq, message=why(r, "Return failed")):  # 409 not_checked_out: the Hub's sentence
        beep.beep("nothing")
        speech.say(r.get("message") or "Return failed.")


def on_yellow(long_press):
    """Yellow: take the picture (new tag), take the weight, or (long press, weight taken) save."""
    with st.lock:
        step, seq, nfc_id = flow["step"], flow["seq"], st.state["tag"]
    log.info("yellow %s at %s", "long" if long_press else "press", step)
    if long_press and step == "idle" and not api().paired:
        ask_to_pair()
        return
    with st.lock:
        back, left = bool(flow.get("returning")), flow.get("waiting")
        older = bool(flow.get("older"))
    if left and older and not long_press and step == "ready":
        go(step, seq, message="Hold red, scan again")
        beep.beep("nothing")
        speech.say(OLDER_HUB_SAID)
        return
    if left and not long_press and step == "ready":  # what was sent once is not weighed again
        go(step, seq, message="Retry last save")
        beep.beep("nothing")
        speech.say("Hold yellow to send the last save again.")
        return
    if long_press and step == "ready":
        if go("saving", seq):  # only for the attempt the press was on
            spawn(save, seq)
    elif long_press and step == "weigh" and back:  # a checked-out spool: skip weighing, return it
        if go("saving", seq):
            spawn(send_back, seq)
    elif long_press and step == "camera":
        if go("recognising", seq):
            spawn(recognise, seq, nfc_id)
    elif not long_press and step == "camera":
        spawn(capture_photo, seq)
    elif not long_press and step in ("weigh", "ready") and not has_scale(computer_scale()):
        go(step, seq, message="No scale here")  # also in returning mode: the long press still returns it
        beep.beep("nothing")
        speech.say("No scale here.")
    elif not long_press and step in ("weigh", "ready"):
        computer = computer_scale()
        with st.lock:
            grams = weight_now(computer)
            if grams is not None:
                st.state.update(held=grams, held_at=time.time())
        if grams is None:
            with st.lock:
                sc = scale_reading(computer)
            bad_unit = bool(sc and sc["status"].startswith("unit "))
            go(step, seq, message="Set scale to grams" if bad_unit else "Scale not settled")
            beep.beep("nothing")
            speech.say("Set the scale to grams." if bad_unit else "Put the spool on the scale and wait for it to settle.")
        else:
            go("ready", seq)
            beep.beep("hold")
            speech.say(f"{grams:.0f} grams. Hold yellow to save.")
    else:  # a long press outside ready, or a press while waiting on the server
        beep.beep("nothing")
        if step in ("idle", "done", "phone"):
            go(step, seq, message="Scan a tag first")


def reset():
    """Forget the scan, weight, picture and flow (callers hold the lock)."""
    flow["seq"] += 1
    st.state.update(tag=None, tag_at=None, held=None, held_at=None, photo=None, photo_at=None, photos=[])
    flow.update(spool=None, filament=None, display=[], returning=False, keyed=False, waiting=None, older=False)


def delete_last_photo() -> bool:
    """Remove the most recently captured photo in the camera step."""
    with st.lock:
        if flow["step"] != "camera":
            return False
        photos = st.state.get("photos")
        if not isinstance(photos, list) or not photos:
            return False
        photos.pop()
        st.state["photo"] = photos[-1] if photos else None
        st.state["photo_at"] = time.time() if photos else None
        flow.update(at=time.time(), message="")
        left = len(photos)
    st.panel_dirty.set()
    log.info("red: removed last photo (%d left)", left)
    beep.beep("discard")
    speech.say(f"Photo removed. {left} left." if left else "Photo removed.")
    return True


def on_red(long_press: bool = False):
    """Red: undo last photo in camera (short press when >= 1 photo), reject AI match at weigh/ready (long press), else cancel."""
    if not long_press:
        with st.lock:
            undo_photo = flow["step"] == "camera" and bool(st.state.get("photos"))
        if undo_photo:
            delete_last_photo()
            return
    with st.lock:
        if long_press and flow["step"] in ("weigh", "ready") and flow.get("filament") and not flow.get("spool"):
            flow["seq"] += 1
            st.state.update(held=None, held_at=None, photo=None, photo_at=None, photos=[])
            left = flow.get("waiting")
            flow.update(filament=None, display=[], waiting=None, older=False)
            st.state["blink_until"] = time.time() + 0.7
            reject = True
        else:
            reject = False
            busy = flow["step"] != "idle"
            reset()
            st.state["blink_until"] = time.time() + 0.7 if busy else 0
    if reject:
        if left:  # the next save is another one; if this one did arrive, its spool has the tag and the Hub refuses a second
            waiting.drop(api(), left)
        log.info("red long: reject AI match")
        go("camera", message="Match rejected, retry")
        beep.beep("discard")
        speech.say("Match rejected. Take new photos.")
        return
    log.info("red: reset")
    go("idle")
    beep.beep("discard" if busy else "nothing")
    if busy:
        speech.say("Cancelled.")


def flow_tick(now):
    """Timeouts: back to idle after STATION_FLOW_TIMEOUT of no progress, or DONE_SECONDS after a save."""
    global _last_scale_snap
    with st.lock:
        step, at, msg = flow["step"], flow["at"], flow["message"]
        if step == "idle":
            _last_scale_snap = None
            if msg and now - at > IDLE_MSG_SECONDS:
                flow["message"] = ""
                st.panel_dirty.set()
            return
        if step == "weigh":
            sc = st.state["scale"] if st.state["scale"] is not None else st.state.get("panel_scale")
            snap = (sc.get("grams"), sc.get("status")) if sc else None
            if snap != _last_scale_snap:
                _last_scale_snap = snap
                st.panel_dirty.set()
        else:
            _last_scale_snap = None
        if step == "pairing" or now - at <= (DONE_SECONDS if step == "done" else st.settings["flow_timeout"]):
            return
        reset()
    log.info("flow timeout at %s", step)
    if step == "done":
        go("idle")
    else:
        go("idle", message="Timed out")
        beep.beep("discard")
        speech.say("Timed out.")


def tick_loop():
    """The flow's timeouts once a second, panel or not: a tap's flow (and /state's tag) goes back to idle."""
    while True:
        time.sleep(1)
        try:
            flow_tick(time.time())
        except Exception:  # noqa: BLE001 - one bad tick must not end the timeouts for the rest of the run
            log.exception("flow tick")


def ask_to_pair() -> bool:
    """Not paired: ask the server in STATION_SERVER (pair_request.py); the screen shows the code to compare."""
    from . import pair_request

    def show():
        with st.lock:
            on = flow["step"] in ("idle", "pairing")
        if on:
            go("pairing" if pair_request.status["state"] in ("asking", "code") else "idle",
               message=pair_request.status["message"])
    started = pair_request.ask(name=socket.gethostname(), say=speech.say, show=show)
    if not started:
        beep.beep("nothing")
        go("idle", message="No server set" if pair_request.server_address() is None else "Already asking")
    return started


def lamp_default(step) -> str:
    """The lamp the table above lights for `step`: "off", "yellow", "red" or "both"."""
    y, r = STEP_LAMPS[step]
    return "both" if y and r else "yellow" if y else "red" if r else "off"


def lamp_modes(step, choice=None):
    """(yellow, red) lamp modes for `step` when the owner chose `choice` for it on the station's page (one
    lamp per step of the intake). The table's own pattern stays (a blink is still a blink); only which lamp shows it
    changes: with one lamp chosen that lamp takes the step's pattern (the yellow lamp's, else the red's), "both" gives each
    lamp its own pattern (or the shared one where the table leaves it dark), "off" none. No choice: the table."""
    y, r = STEP_LAMPS[step]
    if choice not in LAMP_CHOICES or choice == lamp_default(step):
        return y, r
    pattern = y or r
    return {"off": (0, 0), "yellow": (pattern, 0), "red": (0, pattern), "both": (y or pattern, r or pattern)}[choice]


def lamps(now):
    """(yellow, red) lamp modes for the step; red blinks three times after a cancel."""
    with st.lock:
        y, r = lamp_modes(flow["step"], st.lamp_map.get(flow["step"]))
        if now < st.state["blink_until"]:
            r = 3
    return y, r


def _scale_hint(sc) -> str:
    """Short OLED status line for the live scale reading."""
    if not sc:
        return ""
    status = sc.get("status", "")
    grams = sc.get("grams")
    if status == "stable":
        return f"{grams:.0f} g (steady)" if grams is not None else "Steady"
    if status == "moving":
        return f"{grams:.0f} g (settling)" if grams is not None else "Settling..."
    if status == "zero":
        return "Scale at zero"
    if status == "negative":
        return "Scale below zero"
    if status == "overload":
        return "Scale overloaded"
    if status == "calibrate":
        return "Needs calibrating"
    if status == "re_zero":
        return "Needs zeroing"
    if status.startswith("unit "):
        return "Set scale to grams"
    return status


def screen():
    """The display's five rows (title, 4 body lines) for the current step; the panel adds room air at the bottom.
    The server's display lines fill the title and body rows 1-2; rows 3-4 are the station's hint and message."""
    paired = api().paired  # off the lock: it looks at the pairing files
    computer = computer_scale()
    with st.lock:
        f, held = dict(flow), st.state["held"]
        photo_count = len(st.state.get("photos") or [])
        sc = scale_reading(computer)
    what = f["spool"] or f["filament"] or {}
    d = [x for x in f["display"] if x] or [
        "Spool #%s" % what["id"] if f["spool"] and what.get("id") else "Recognised",
        " ".join(x for x in (what.get("vendor"), what.get("name")) if x), what.get("material") or ""]
    d += ["", "", "", ""]
    step, msg = f["step"], f["message"]
    back = bool(f.get("returning"))
    ai_matched = bool(f.get("filament") and not f.get("spool"))
    scale_hint = _scale_hint(sc)
    from . import pair_request
    code = pair_request.status["code"]
    camera_rows = (
        [f"{photo_count} photo{'s' if photo_count != 1 else ''}", "Yellow: add photo", "Hold yellow: AI", "Red: undo / Hold:quit", msg]
        if photo_count > 0 else
        ["New Tag Scanned", "Yellow: take photo", "Hold yellow: AI", "Red: cancel", msg]
    )
    rows = {
        "pairing": ["Pair code", f"{code[:3]} {code[3:]}" if code else "Asking...",
                    "Compare it on the" if code else "", "setup page: Devices" if code else "", msg],
        "idle": ["Ready", "Scan a spool's tag", "", "", msg] if paired else
                ["Not paired", "Hold yellow to ask", "the kit server, or", "run: station pair", msg],
        "lookup": ["Tag scanned", "Looking it up...", "", "", ""],
        "camera": camera_rows,
        "recognising": ["Recognising...", "Please wait", "", "", "Red cancels"],
        "weigh": ["Returning", d[0], d[1], "Yellow: weigh it", msg or scale_hint or "Hold: skip weighing"] if back else
                 [d[0], d[1], d[2], "Press yellow: weigh", msg or scale_hint or ("Hold red: reject AI" if ai_matched else "")],
        "ready": ["%.0f g" % held if held is not None else "-", d[0], d[1],
                  "Older Hub" if f.get("waiting") and f.get("older") else "Hold yellow: save",
                  msg or ("Yel:reweigh Red:rej" if ai_matched else "Press yel: re-weigh")],
        "saving": ["Saving...", d[0], d[1], "", ""],
        "done": [d[0], d[1], d[2], d[3] if back else "", ""],
        "phone": ["Use phone"] + [x for x in d if x.lower() != "use phone"][:2] + ["Red: start over", ""],
    }[step]
    return [ascii_text(rows[0], TITLE_WIDTH)] + [ascii_text(r) for r in rows[1:]]

