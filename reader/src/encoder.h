// Interrupt-driven quadrature rotary encoder + debounced push button.
#pragma once

#include <cstdint>

#include "menu.h"
#include "reader_state.h"

// Configure encoder GPIOs, seed quadrature state, and attach edge interrupts.
void initEncoder();

// Atomically read and clear accumulated whole detents since the last call.
int16_t takeEncoderDetents();

// Raw debounced-ready push switch level.
bool swPressed();

// Sample and debounce the push button via ReaderState::button.
reader::BtnEvent pollButton(ReaderState& st, uint32_t nowMs);
