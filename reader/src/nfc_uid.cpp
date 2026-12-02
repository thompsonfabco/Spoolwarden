// PN532 UID formatting matching nfc2klipper / Spoolman extra.nfc_id.
#include "nfc_uid.h"

String formatUid(const uint8_t* uid, uint8_t len) {
  String s;
  for (uint8_t i = 0; i < len; i++) {
    if (i) s += ':';
    s += String(uid[i], HEX);  // String(HEX) already drops the leading zero
  }
  return s;
}
