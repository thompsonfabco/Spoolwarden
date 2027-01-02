// When the buzzer sounds: how many beeps, how long, 60 ms apart. It only keeps the times; src/main.cpp drives the pin.
// No Arduino headers (host tests).
#pragma once
#include <stdint.h>

namespace panel {

struct Beeper {
  static const uint32_t GAP_MS = 60;  // silence between two beeps

  uint16_t hz = 0;      // the pitch asked for
  uint16_t ms = 0;      // one beep's length
  uint8_t left = 0;     // beeps still to start
  uint32_t nextAt = 0;  // when the next one starts
  uint32_t endAt = 0;   // when the sounding one ends

  // Replaces whatever was queued; the first beep is due at once.
  void ask(uint16_t pitch, uint16_t length, uint8_t count, uint32_t now) {
    hz = pitch;
    ms = length;
    left = count;
    nextAt = now;
  }
  // The panel's own answer to a button: a low note with no station (the press goes nowhere), else a high click for a
  // long press.
  void forPress(char kind, bool offline, uint32_t now) {
    if (offline) ask(350, 180, 1, now);
    else if (kind == 'L') ask(2400, 45, 1, now);
  }
  // True when a beep is to start now, at `hz`.
  bool start(uint32_t now) {
    if (!left || (int32_t)(now - nextAt) < 0) return false;
    left--;
    endAt = now + ms;
    nextAt = endAt + GAP_MS;
    return true;
  }
  // For a sounding beep: its time is up.
  bool over(uint32_t now) const { return (int32_t)(now - endAt) >= 0; }
};

}  // namespace panel
