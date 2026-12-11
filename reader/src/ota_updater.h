// Signed OTA firmware updates and bootloader rollback confirmation.
#pragma once

#include <cstdint>

#include "reader_state.h"

bool verifySig(const ReaderState& st, const uint8_t imgHash[32], int64_t build, const char* sigB64);
void checkForUpdate(ReaderState& st);
// beforeRestart runs once, right before the restart that follows a flashed image (nullptr = none)
void otaCheck(ReaderState& st, void (*beforeRestart)(ReaderState&) = nullptr);
void confirmOtaImage(ReaderState& st);
