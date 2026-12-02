// Interrupt-driven quadrature rotary encoder + debounced push button.
#include "encoder.h"

#include <Arduino.h>

#include "reader_config.h"

namespace {

// Full-step Gray-code transition table, indexed [prevCLKDT<<2 | currCLKDT]:
// sums valid quarter-steps (4 per detent); invalid transitions return 0, which
// gives free contact debounce.
static const int8_t ENC_TABLE[16] = {
   0, -1,  1,  0,
   1,  0,  0, -1,
  -1,  0,  0,  1,
   0,  1, -1,  0
};

volatile uint8_t encState   = 0;  // last (CLK,DT) in the low 2 bits
volatile int8_t  encAccum   = 0;  // quarter-steps since last detent
volatile int16_t encDetents = 0;  // whole detents waiting for loop()

void IRAM_ATTR encISR() {
  encState = ((encState << 2) |
              (digitalRead(PIN_ENC_CLK) << 1) |
               digitalRead(PIN_ENC_DT)) & 0x0F;
  encAccum += ENC_TABLE[encState];
  if      (encAccum >=  4) { encDetents++; encAccum = 0; }
  else if (encAccum <= -4) { encDetents--; encAccum = 0; }
}

}  // namespace

void initEncoder() {
  pinMode(PIN_ENC_CLK, INPUT_PULLUP);
  pinMode(PIN_ENC_DT,  INPUT_PULLUP);
  pinMode(PIN_ENC_SW,  ENC_SW_TO_VCC ? INPUT_PULLDOWN : INPUT_PULLUP);
  encState = ((digitalRead(PIN_ENC_CLK) << 1) | digitalRead(PIN_ENC_DT)) & 0x03;
  attachInterrupt(digitalPinToInterrupt(PIN_ENC_CLK), encISR, CHANGE);
  attachInterrupt(digitalPinToInterrupt(PIN_ENC_DT),  encISR, CHANGE);
}

int16_t takeEncoderDetents() {
  int16_t d;
  noInterrupts();
  d = encDetents;
  encDetents = 0;
  interrupts();
  return d;
}

bool swPressed() {
  return digitalRead(PIN_ENC_SW) == (ENC_SW_TO_VCC ? HIGH : LOW);
}

reader::BtnEvent pollButton(ReaderState& st, uint32_t nowMs) {
  return st.button.update(swPressed(), nowMs);
}
