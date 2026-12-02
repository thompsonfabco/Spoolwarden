"""The button panel (station/panel/ firmware + PANEL.md in the repo): an ESP32-C3 on USB serial with a buzzer, an OLED,
a speaker and two lit buttons, yellow (Hold) and red (Discard), relayed to the intake flow (`flow`).

The station keeps the panel's firmware current: a panel whose HELLO version differs from the bundled one
(STATION_PANEL_FW, VERSION beside it) is reflashed over USB with esptool, once per version per run, then found
again; if the flash doesn't take the panel is used as it is. STATION_PANEL_FLASH=0 turns that off.

The panel is found by its HELLO: ttyACM ports with USB vendor 303a (the C3), then ttyUSB; an old CH340 panel and the
PN532 board can swap ttyUSB numbers, so the reader gets the other port (NFC_DEVICE=auto).
Protocol (firmware 11), 115200 baud, one line each: PC -> panel `?`, `L <yellow> <red>` (lamp modes 0-4, resent every
second), `D <row> [text]` (OLED row 0 the title, 1-4 the body; sent when it changes), `B <hz> <ms> [count]`, `V <percent>` (speech volume, 0-100);
`A <n>` + n raw bytes (speech, see `speech`);
panel -> PC `HELLO intake-panel <version> [<chip>]` (firmware 10: `esp32c3`; no chip token: an ESP8266), `P H` / `P D` (the yellow / red button, a short press, on release),
`L H` / `L D` (the yellow / red button held 0.8 s), `AIR <C> <RH|-> <hPa>` (see `air`),
`W <grams> <0|1 settled>` (a scale on the panel: used as the scale when the computer has none);
firmware 11 adds `TAG <uid hex>` (a tag read by the PN532 on the panel's I2C bus, handled like the USB reader's, and
the same tag from either reader within 2 s is one tap: `nfc.on_identifier`) and `NFC ok` / `NFC none` (whether that
PN532 answers, after each HELLO and when it changes).

`H` is yellow and `D` red, as PANEL.md wires them. A panel wired the other way round (yellow's button and
lamp on red's pins) sets station.panel_swap (STATION_PANEL_SWAP=1): the buttons' roles and the `L` lamp modes are swapped
here, so the wiring never needs a reflash. Firmware 9 reports both buttons alike for that; a long press on red
cancels like a short one.

The same lines also run over Wi-Fi (`panel_net`): the panel dials the station's TLS port and says `HELLO
intake-panel <version> <chip> <token>`. A panel on USB wins over one on Wi-Fi.
"""
from __future__ import annotations

import contextlib
import logging
import math
import os
import re
import subprocess
import time

from . import air, flow, nfc, panel_flash, panel_net, scale, wire
from . import state as st

log = logging.getLogger("intake-station")


def on_line(line: bytes):
    """One line from the panel: a button for the flow, or the room air."""
    if line in (b"P H", b"L H", b"P D", b"L D"):
        kind, pin = line.split()
        if (pin == b"H") != st.settings["panel_swap"]:  # yellow: advance, a long press saves
            flow.on_yellow(kind == b"L")
        else:  # red: cancel, short or long (long at weigh/ready rejects AI match)
            flow.on_red(True) if kind == b"L" else flow.on_red()
    elif line.startswith(b"AIR "):
        air.on_air(line)
    elif line.startswith(b"W "):  # a scale on the panel
        on_scale(line)
    elif line.startswith(b"TAG "):  # the panel's own PN532 (firmware 11): same path as the USB reader
        hexid = line[4:].strip()
        if not re.fullmatch(rb"(?:[0-9a-fA-F]{2}){4}|(?:[0-9a-fA-F]{2}){7}|(?:[0-9a-fA-F]{2}){10}", hexid):
            log.warning("button panel: ignoring TAG line %r (not 4, 7 or 10 bytes of contiguous hex)", line[:40])
            return
        nfc.on_identifier(bytes.fromhex(hexid.decode("ascii")))
    elif line in (b"NFC ok", b"NFC none"):
        with st.panel_lock:
            st.ports["panel_nfc"] = line == b"NFC ok"
        log.info("button panel NFC reader: %s", line[4:].decode())
    elif line.startswith(b"HELLO intake-panel"):  # unasked: the panel reset without its port dropping
        if line.split()[3:4] == [b"esp32c3"]:
            send_volume()  # it forgot the volume
        st.panel_resend.set()
        st.panel_dirty.set()


def on_scale(line: bytes):
    """`W <grams> <0|1 settled>` from the panel: the scale reading, in the shape the computer's own scale gives, when
    the computer has none (the flow's own use of it is flow.py's). A malformed line is ignored."""
    parts = line.split()
    try:
        if len(parts) != 3:
            raise ValueError
        grams = float(parts[1])
        settled = {b"0": False, b"1": True}[parts[2]]
        if not math.isfinite(grams) or abs(grams) > 100000:
            raise ValueError
    except (KeyError, ValueError):
        log.warning("button panel: ignoring W line %r", line[:40])
        return
    with st.lock:   # what the panel itself says, whichever scale the station uses (WL3 reads it)
        st.state["panel_scale"] = {"grams": round(grams, 1), "status": "settled" if settled else "unsettled", "unit": "g"}
    if scale.find_scale():  # the computer's own scale wins
        with st.lock:
            st.panel_scale["on"] = False
        return
    now = time.time()
    with st.lock:
        st.state.update(scale={"grams": round(grams, 1), "status": "stable" if settled else "moving", "unit": 2,
                               "stable": settled}, scale_at=now)
        if settled and grams >= st.settings.get("min_grams", st.MIN_GRAMS):
            st.state.update(last=round(grams, 1), last_at=now)
        st.panel_scale["on"] = True
    st.panel_dirty.set()


def forget_panel_scale():
    """The panel went away: a scale reading it sent is no longer a reading."""
    with st.lock:
        st.state["panel_scale"] = None
        if st.panel_scale["on"]:
            st.state.update(scale=None, scale_at=None)
            st.panel_scale["on"] = False


class Shown:
    """What this panel shows: the lamp modes last sent (and when) and its five display rows."""

    def __init__(self):
        self.lamps, self.at, self.rows = None, 0.0, [None] * 5


def refresh(seen: Shown, now: float) -> bool:
    """Keep the panel current: the lamps when they change, every second (its 5 s watchdog) or when the flow moved,
    then any display row that changed. False when the panel went away."""
    if st.panel_resend.is_set():  # a reset panel shows nothing: forget what was sent
        st.panel_resend.clear()
        seen.lamps, seen.rows = None, [None] * 5
    modes = flow.lamps(now)
    if modes != seen.lamps or now - seen.at >= 1 or st.panel_dirty.is_set():
        st.panel_dirty.clear()
        if not wire.panel_send("L %d %d" % (modes[::-1] if st.settings["panel_swap"] else modes)):
            return False
        seen.lamps, seen.at = modes, now
        for i, row in enumerate(flow.screen()):
            if row != seen.rows[i] and wire.panel_send(("D %d %s" % (i, row)).rstrip()):
                seen.rows[i] = row
    return True


def fw_version():
    """The version of the panel firmware bundled with the station (VERSION beside STATION_PANEL_FW), or None."""
    fw = st.settings["panel_fw"]
    try:
        return open(os.path.join(os.path.dirname(fw), "VERSION")).read().strip() if os.path.exists(fw) else None
    except OSError:
        return None


def flash_panel_result(dev, version, have=None):
    """Write the bundled firmware to the ESP32-C3 panel on dev with esptool (panel_flash picks the image: program only
    for a wireless panel, else the whole one; have is the panel's HELLO version, None for a blank board). Never touches
    the reader's port; the panel's port stays claimed (ports["panel"]) so nfcpy never opens it meanwhile. Returns
    panel_flash.Flash(ok, whole, notice); notice is also left in st.state["flash_notice"] for the station's answer
    (GET /state); a new flash clears the old one first, and a panel that connects over Wi-Fi afterwards clears it."""
    st.clear_flash_notice()
    result = panel_flash.flash(dev, have, version)
    if result.notice:
        st.set_flash_notice(result.notice)
    return result


def flash_panel(dev, version, have=None):
    """flash_panel_result, as a bool: True only when esptool exits 0."""
    return flash_panel_result(dev, version, have).ok


def _older(have, want) -> bool:
    """The panel's firmware is older than the bundled one. Versions are whole numbers; one the panel does not say
    plainly (a missing or garbled HELLO field) counts as older, as before; a bundled one that is not a number never
    makes anything older."""
    try:
        w = int(str(want).strip())
    except ValueError:
        return False
    try:
        return int(str(have).strip()) < w
    except (TypeError, ValueError):
        return True


def update_firmware(ser):
    """Reflash the ESP32-C3 panel behind ser if it runs OLDER firmware than the bundled one (a newer panel, say from a
    later release on another station, is never flashed down). True when it was flashed (ser is closed; look for the
    panel again). Once per bundled version and run, so a build that won't take can't loop; then the panel is used as
    it is."""
    want = fw_version()
    if not want or ser.panel_version == want:
        return False
    if not _older(ser.panel_version, want):
        log.info("button panel runs firmware %s, newer than the bundled %s; using it as it is", ser.panel_version, want)
        return False
    if ser.panel_chip != "esp32c3":  # an ESP8266 panel: the C3 image would not run on it; never flash it
        log.warning("button panel runs old firmware %s (an ESP8266, not the bundled %s); using it as it is",
                    ser.panel_version, want)
        return False
    if st.settings["panel_flash"] and want not in st.flashed:
        st.flashed.add(want)
        with contextlib.suppress(Exception):
            ser.close()
        flash_panel(ser.port, want, ser.panel_version)
        return True
    log.warning("button panel runs firmware %s, not the bundled %s; using it as it is (%s)",
                ser.panel_version, want,
                "STATION_PANEL_FLASH=0" if not st.settings["panel_flash"] else "flashing it didn't take")
    return False


def open_panel(dev):
    """Open dev and return it if a panel answers with HELLO (it resets when the port opens, then says HELLO)."""
    import serial  # the [station] extra; only the panel loop needs it
    ser = serial.Serial()
    ser.port, ser.baudrate, ser.timeout = dev, 115200, 0.3
    ser.write_timeout = 1  # a stalled port must not hold panel_lock for long
    ser.dtr = ser.rts = False  # don't hold the board in reset or flash mode
    try:
        ser.open()
        end, asked = time.time() + 3, False
        while time.time() < end:
            hello = ser.readline().split()
            if hello[:2] == [b"HELLO", b"intake-panel"]:
                ser.panel_version = hello[2].decode(errors="replace") if len(hello) > 2 else "?"
                ser.panel_chip = hello[3].decode(errors="replace") if len(hello) > 3 else None  # none: ESP8266
                return ser
            if not asked and time.time() > end - 1.5:
                ser.write(b"?\n")  # it didn't reset on open: ask
                asked = True
    except Exception:
        pass
    with contextlib.suppress(Exception):
        ser.close()
    return None


def blank_c3_ports():
    """The ttyACM ports of an Espressif USB device (303a) that give no HELLO within 3 s: candidates for a first flash.
    Never a ttyUSB port (the PN532 or an old panel). A Printer Station plugged in for power looks the same as a blank
    board, so these are only candidates; the owner confirms each one."""
    blank = []
    for dev in st.panel_ttys():
        if not os.path.basename(dev).startswith("ttyACM") or st.usb_vendor(dev) != st.PANEL_VENDOR:
            continue
        ser = open_panel(dev)
        if ser:
            with contextlib.suppress(Exception):
                ser.close()
        else:
            blank.append(dev)
    return blank


def find_panel():
    """One pass over the USB serial ports (skipping the reader's): the panel's port, or None. Records the result in
    ports["panel"] and sets `probed`, so the reader loop then takes another port."""
    ser = None
    for dev in st.panel_ttys():
        if dev != st.ports["nfc"] and (ser := open_panel(dev)):
            break
    with st.panel_lock:
        wifi_up = getattr(st.panel["ser"], "wifi", False)
        if ser:
            st.ports["panel"] = ser.port
            if not wifi_up:
                st.ports["panel_version"] = ser.panel_version
                st.ports["panel_chip"] = ser.panel_chip
                st.ports["panel_nfc"] = None  # until the panel says
        elif not wifi_up:
            st.ports["panel"] = None
            st.ports["panel_version"] = None
            st.ports["panel_chip"] = None
            st.ports["panel_nfc"] = None
    # else a panel on Wi-Fi is connected and the USB search found none: its HELLO set the version, chip and nfc, and the
    # speech format and volume read them; only a panel found on USB replaces them
    st.probed.set()  # after ports["panel"], so a waiting reader never sees the panel's port as free
    return ser


def warn_swap_needs_fw9(version):
    """station.panel_swap with a panel older than firmware 9: its D2 button has no long press, so a swapped yellow
    can't save. Say so; the panel is used as it is (panel_flash may be off on purpose). True when warned."""
    if not st.settings["panel_swap"]:
        return False
    try:
        if int(version) >= 9:
            return False
    except (TypeError, ValueError):
        pass
    log.warning("station.panel_swap is on but the panel runs firmware %s: yellow (on D2) can't long-press to save "
                "until it has firmware 9 or later; an ESP8266 panel has to be reflashed by hand, or replaced with "
                "the C3 panel", version)
    return True


def send_volume():
    """Tell the C3 panel the speaker volume (percent). A setting change rewrites the drop-in and restarts the
    service, so one send when the panel is found covers changes; the Hub's live volume (`POST /voice`) is sent as it comes."""
    return wire.panel_send("V %d" % st.voice_value("volume"))


EMPTY_PASSES, SLOW_SECONDS = 3, 60  # after this many passes without a panel, look every SLOW_SECONDS


def wait_for_panel(misses):
    """Wait between passes when no panel was found: 5 s at first, then up to SLOW_SECONDS, cut short when the list of
    ports changes (a plugged-in panel is found without the station opening every port on a station that has none)."""
    if misses <= EMPTY_PASSES:
        time.sleep(5)
        return
    ports = st.panel_ttys()
    for _ in range(SLOW_SECONDS // 5):
        time.sleep(5)
        if st.panel_ttys() != ports:
            return


def panel_loop():
    """Find the button panel among the USB serial ports, then relay its presses and keep its lamps current."""
    misses = 0
    panel_net.start()  # the Wi-Fi listener, when station.panel_link is wifi
    while True:
        ser = find_panel()
        if not ser:
            misses += 1
            wait_for_panel(misses)
            continue
        misses = 0
        log.info("button panel on %s (firmware %s)", ser.port, ser.panel_version)
        if update_firmware(ser):
            continue  # look for it again: it boots the new firmware and says HELLO
        warn_swap_needs_fw9(ser.panel_version)
        with st.panel_lock:
            st.panel["ser"] = ser
            st.ports["panel_version"] = ser.panel_version
            st.ports["panel_chip"] = ser.panel_chip
            st.ports["panel_nfc"] = None  # until the panel says
        if ser.panel_chip == "esp32c3":
            send_volume()
        seen = Shown()
        try:
            while True:
                with st.panel_lock:
                    if st.panel["ser"] is not ser:
                        break
                on_line(ser.readline().strip())
                if not refresh(seen, time.time()):  # the flow's timeouts: flow.tick_loop
                    break
        except Exception as e:  # unplugged
            log.warning("panel %s: %s", ser.port, e)
        with st.panel_lock:
            if st.panel["ser"] is ser:
                st.panel["ser"] = None
            wifi_up = getattr(st.panel["ser"], "wifi", False)
            st.ports["panel"] = None
            if not wifi_up:
                st.ports["panel_version"] = st.ports["panel_chip"] = st.ports["panel_nfc"] = None
        with contextlib.suppress(Exception):
            ser.close()
        if not wifi_up:
            forget_panel_scale()
        log.info("button panel gone")
        time.sleep(2)
