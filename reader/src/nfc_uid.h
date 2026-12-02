// PN532 UID formatting matching nfc2klipper / Spoolman extra.nfc_id.
#pragma once

#include <Arduino.h>
#include <cstdint>

// Lowercase hex, NO leading zeros, colon-separated -> "4:c7:96:11:9:22:89"
String formatUid(const uint8_t* uid, uint8_t len);
