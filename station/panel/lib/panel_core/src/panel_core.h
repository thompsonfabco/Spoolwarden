// Pure logic of the intake panel firmware: command lines, lamp and button timing, speech sample conversion.
// No Arduino headers, so it runs in the host tests (test/test_core). Protocol: see ../../../src/main.cpp.
#pragma once
#include <stdint.h>

namespace panel {

// One command line from the PC. kind is the line's first letter and says which fields carry what:
//   '?'  HELLO request
//   'L'  lamps: a = yellow (Hold) mode, b = red (Discard) mode, each 0-4
//   'D'  display row: a = row 0-4, text = what follows "D <row> " (it points into the line, no copy), or "" for a bare
//        "D <row>", which clears the row
//   'B'  beep: a = hz 100-10000, b = ms 1-2000, c = count (1 when not given, clamped to 1-5)
//   'A'  speech block: a = how many raw bytes follow, 1-1024
//   'V'  speaker volume: a = percent 0-100
struct Command {
  char kind;         // the command letter
  int a, b, c;       // its numbers, as listed above
  const char *text;  // 'D' only, else nullptr
};

// True and fills `out` for a valid line; false for an unknown command or a number out of range (`out` is then
// unspecified).
bool parseLine(const char *line, Command &out);

// Whether a lamp in `mode` is lit `ms` after the mode was set: 0 off, 1 on, 2 flash (250 ms), 3 three blinks of 90 ms
// then off, 4 rapid (60 ms).
bool lampLit(uint8_t mode, uint32_t ms);

// One lamp's mode and when it began.
struct LampState {
  uint8_t mode = 0;    // 0-4, see lampLit()
  uint32_t since = 0;  // when the mode last changed
  // A mode over 4 is ignored; the same mode again does not restart its blinking.
  void set(uint8_t m, uint32_t now);
  bool lit(uint32_t now) const { return lampLit(mode, now - since); }
};

// A debounced button with short and long presses, fed the raw state on every loop pass.
struct ButtonTimer {
  static const uint32_t DEBOUNCE_MS = 30;  // a new state counts this long after the old one was last seen
  static const uint32_t LONG_MS = 800;     // held this long is a long press
  bool down = false;                       // the debounced state
  bool fired = false;                      // this press already gave its 'L'
  uint32_t steadyAt = 0;                   // when the raw state last agreed with `down`
  uint32_t pressedAt = 0;                  // when this press began
  // 'P' on the release of a press that gave no 'L', 'L' once when held LONG_MS, else 0.
  char poll(bool pressed, uint32_t now);
};

// When something was last heard from, if ever.
struct Heartbeat {
  bool heard = false;  // mark() was called since the last forget()
  uint32_t at = 0;     // when it was last called
  void mark(uint32_t now) { heard = true; at = now; }
  void forget() { heard = false; }
  bool within(uint32_t now, uint32_t ms) const { return heard && now - at <= ms; }
  // within(), and a mark found too old is forgotten: it cannot look recent again when the clock wraps.
  bool stillWithin(uint32_t now, uint32_t ms) {
    if (!within(now, ms)) forget();
    return heard;
  }
};

// Unsigned 8-bit speech sample (128 = silence) to signed 16-bit with the volume (0-100 %) applied.
int16_t toPcm(uint8_t sample, uint8_t volumePct);

// The last sample faded linearly to 0 over 400 samples (50 ms at 8 kHz) of an empty ring; 0 after that.
int16_t fadeTowardSilence(int16_t last, uint32_t samplesSinceEmpty);

}  // namespace panel
