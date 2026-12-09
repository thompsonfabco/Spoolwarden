"""Room air from the panel's BME280, or a BMP280 + AHT20 board: the panel sends `AIR <C> <RH%|-> <hPa|->` every
10 s; /state shows the latest as "air" and drops it a minute after the panel goes quiet."""
from __future__ import annotations

import time

from . import state as st


def on_air(line):
    """ "AIR <C> <RH%|-> <hPa|->" from the panel's BME280 or BMP280 + AHT20 ("-": that sensor isn't fitted)."""
    try:
        t, rh, hpa = line.decode().split()[1:4]
        air = {"temp_c": float(t), "rh": None if rh == "-" else float(rh), "hpa": None if hpa == "-" else float(hpa)}
    except ValueError:
        return
    with st.lock:
        st.state.update(air=air, air_at=time.time(), air_seen_monotonic=time.monotonic(),
                        air_sequence=max(time.time_ns(), st.state.get("air_sequence", 0) + 1))


def observation(epoch):
    """The same local panel reading; legacy panel messages have no CRC or heater evidence."""
    from .. import __version__
    with st.lock:
        air = st.state.get("air")
        seen = st.state.get("air_seen_monotonic")
        seq = st.state.get("air_sequence")
        if not air or air.get("rh") is None or seen is None or seq is None:
            return None
        age = time.monotonic() - seen
        if not 0 <= age <= 60:
            return None
        return {"epoch": epoch, "sequence": seq, "temperature_c": air["temp_c"], "humidity_pct": air["rh"],
                "sample_age_s": age, "quality": "unverified", "firmware": __version__}
