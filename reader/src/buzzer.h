// Buzzer driver using a declarative tone pattern table.
#pragma once

#include "reader_state.h"

enum class BuzzPattern {
  OK,       // set / unload / OTA OK
  UNKNOWN,  // tag / spool not usable
  ERROR,    // unreachable / error
  TICK,     // knob / button feedback
  QUEUED,   // queued: short-long
  STUCK,    // I2C bus stuck: unplug to power-cycle
};

// Park the buzzer pin at its inactive level (LOW for high-triggered, HIGH for low-triggered).
void buzzIdle(bool buzzerLow);
inline void buzzIdle(const ReaderState& st) { buzzIdle(st.g_rcfg.buzzerLow); }

// Play a pattern from the tone table if buzzerEnabled is true.
void buzzPlay(BuzzPattern pattern, bool buzzerEnabled, bool buzzerLow);
inline void buzzPlay(const ReaderState& st, BuzzPattern pattern) {
  buzzPlay(pattern, st.g_rcfg.buzzerEnabled, st.g_rcfg.buzzerLow);
}
