#include "panel_core.h"
#include <stdio.h>

namespace panel {

static const uint32_t FLASH_MS = 250;  // flash: 2 Hz
static const uint32_t RAPID_MS = 60;   // rapid blink: about 8 Hz
static const uint32_t BLINK3_MS = 90;  // three fast blinks: 90 ms on / 90 ms off
static const uint32_t FADE_SAMPLES = 400;  // 50 ms at 8 kHz

static bool between(int v, int lo, int hi) { return v >= lo && v <= hi; }

// Each reader below gets what follows the command letter.
static bool readLamps(const char *args, Command &out) {
  return sscanf(args, "%d %d", &out.a, &out.b) == 2 && between(out.a, 0, 4) && between(out.b, 0, 4);
}

static bool readRow(const char *args, Command &out) {
  if (args[0] != ' ' || !between(args[1], '0', '4')) return false;
  if (args[2] != ' ' && args[2] != 0) return false;
  out.a = args[1] - '0';
  out.text = args[2] ? args + 3 : "";  // a bare "D <row>" ends here: nothing past its NUL is read
  return true;
}

static bool readBeep(const char *args, Command &out) {
  int count = 1;
  if (sscanf(args, "%d %d %d", &out.a, &out.b, &count) < 2) return false;
  if (!between(out.a, 100, 10000) || !between(out.b, 1, 2000)) return false;
  out.c = count < 1 ? 1 : count > 5 ? 5 : count;
  return true;
}

static bool readNumber(const char *args, int lo, int hi, Command &out) {
  return sscanf(args, "%d", &out.a) == 1 && between(out.a, lo, hi);
}

bool parseLine(const char *line, Command &out) {
  out = Command{line[0], 0, 0, 0, nullptr};
  switch (out.kind) {
    case '?': return true;
    case 'L': return readLamps(line + 1, out);
    case 'D': return readRow(line + 1, out);
    case 'B': return readBeep(line + 1, out);
    case 'A': return readNumber(line + 1, 1, 1024, out);
    case 'V': return readNumber(line + 1, 0, 100, out);
    default: return false;
  }
}

bool lampLit(uint8_t mode, uint32_t ms) {
  if (mode == 1) return true;
  if (mode == 2) return ms / FLASH_MS % 2 == 0;
  if (mode == 3) return ms < 6 * BLINK3_MS && ms / BLINK3_MS % 2 == 0;
  if (mode == 4) return ms / RAPID_MS % 2 == 0;
  return false;
}

void LampState::set(uint8_t m, uint32_t now) {
  if (m > 4 || m == mode) return;
  mode = m;
  since = now;
}

char ButtonTimer::poll(bool pressed, uint32_t now) {
  if (pressed == down) {
    steadyAt = now;
    if (!down || fired || now - pressedAt < LONG_MS) return 0;
    fired = true;
    return 'L';
  }
  if (now - steadyAt < DEBOUNCE_MS) return 0;
  down = pressed;
  steadyAt = now;
  if (!down) return fired ? 0 : 'P';
  pressedAt = now;
  fired = false;
  return 0;
}

int16_t toPcm(uint8_t sample, uint8_t volumePct) {
  int32_t v = ((int32_t)sample - 128) * 256 * (int32_t)volumePct / 100;
  return v > 32767 ? 32767 : v < -32768 ? -32768 : (int16_t)v;
}

int16_t fadeTowardSilence(int16_t last, uint32_t samplesSinceEmpty) {
  if (samplesSinceEmpty >= FADE_SAMPLES) return 0;
  return (int16_t)((int32_t)last * (int32_t)(FADE_SAMPLES - samplesSinceEmpty) / (int32_t)FADE_SAMPLES);
}

}  // namespace panel
