// Buzzer driver: tone pattern table + LEDC PWM output.
// Beeps drive LEDC directly rather than tone(): tone()'s async task ends each
// note at duty 0 and can detach the pin after we've parked it.
#include "buzzer.h"

#include <Arduino.h>
#include <cstddef>

#include "reader_config.h"

namespace {

struct ToneStep {
  uint16_t freqHz;
  uint16_t onMs;
  uint16_t gapMs;
};

struct PatternDef {
  const ToneStep* steps;
  size_t count;
};

// The 3.3 V buzzer is loud only near its resonance: 2 kHz (pleasant) and 4 kHz
// (shrill) tested loudest, so patterns differ by rhythm, with 4 kHz for errors.
static constexpr ToneStep STEPS_OK[]      = {{2000, 90, 60}, {2000, 90, 0}};
static constexpr ToneStep STEPS_UNKNOWN[] = {{2000, 600, 0}};
static constexpr ToneStep STEPS_ERROR[]   = {{4000, 120, 80}, {4000, 120, 80}, {4000, 120, 0}};
static constexpr ToneStep STEPS_TICK[]    = {{2000, 15, 0}};
static constexpr ToneStep STEPS_QUEUED[]  = {{2000, 80, 80}, {2000, 350, 0}};
static constexpr ToneStep STEPS_STUCK[]   = {{4000, 600, 200}, {4000, 600, 0}};

static constexpr PatternDef PATTERNS[] = {
  {STEPS_OK,      sizeof(STEPS_OK)      / sizeof(STEPS_OK[0])},
  {STEPS_UNKNOWN, sizeof(STEPS_UNKNOWN) / sizeof(STEPS_UNKNOWN[0])},
  {STEPS_ERROR,   sizeof(STEPS_ERROR)   / sizeof(STEPS_ERROR[0])},
  {STEPS_TICK,    sizeof(STEPS_TICK)    / sizeof(STEPS_TICK[0])},
  {STEPS_QUEUED,  sizeof(STEPS_QUEUED)  / sizeof(STEPS_QUEUED[0])},
  {STEPS_STUCK,   sizeof(STEPS_STUCK)   / sizeof(STEPS_STUCK[0])},
};

void beepTone(uint16_t freqHz, uint16_t durationMs, bool buzzerLow) {
  if (!ledcAttach(PIN_BUZZER, freqHz, BUZZER_LEDC_BITS)) {
    Serial.printf("beep: ledcAttach(%u Hz) failed\n", freqHz);
  }
  ledcWrite(PIN_BUZZER, BUZZER_DUTY_50PCT);
  delay(durationMs);
  ledcDetach(PIN_BUZZER);
  buzzIdle(buzzerLow);
}

}  // namespace

void buzzIdle(bool buzzerLow) {
  pinMode(PIN_BUZZER, OUTPUT);
  digitalWrite(PIN_BUZZER, buzzerLow ? HIGH : LOW);
}

void buzzPlay(BuzzPattern pattern, bool buzzerEnabled, bool buzzerLow) {
  if (!buzzerEnabled) return;
  const size_t idx = static_cast<size_t>(pattern);
  if (idx >= sizeof(PATTERNS) / sizeof(PATTERNS[0])) return;
  const PatternDef& def = PATTERNS[idx];
  for (size_t i = 0; i < def.count; ++i) {
    beepTone(def.steps[i].freqHz, def.steps[i].onMs, buzzerLow);
    if (def.steps[i].gapMs > 0) delay(def.steps[i].gapMs);
  }
}
