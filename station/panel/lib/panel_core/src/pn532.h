// PN532 NFC module over I2C (7-bit address 0x24; the Elechouse V3 in I2C mode): command frames, the reading of its
// answers and the once-per-presentation rule for a tag. Only SDA and SCL are wired (not IRQ or RSTO), so every read
// starts with a status byte whose bit 0 says that an answer is ready. No Arduino headers (host tests).
#pragma once
#include <stdint.h>
#include <string.h>

static const uint8_t PN532_ADDR = 0x24;  // its I2C address

// A command frame around `n` bytes (command + arguments): 00 00 FF LEN LCS D4 data DCS 00. Returns its length, n + 8.
static inline uint8_t pn532Frame(uint8_t *out, const uint8_t *data, uint8_t n) {
  uint8_t len = (uint8_t)(n + 1);  // D4 counts
  uint8_t sum = 0xD4;              // the data checksum covers D4 and the data
  const uint8_t head[6] = {0x00, 0x00, 0xFF, len, (uint8_t)(0x100 - len), 0xD4};
  memcpy(out, head, sizeof head);
  for (uint8_t i = 0; i < n; i++) {
    out[sizeof head + i] = data[i];
    sum = (uint8_t)(sum + data[i]);
  }
  out[sizeof head + n] = (uint8_t)(0x100 - sum);
  out[sizeof head + n + 1] = 0x00;
  return (uint8_t)(n + 8);
}

static inline bool pn532Ready(const uint8_t *r) { return r[0] & 1; }

// r: the status byte and 6 more.
static inline bool pn532IsAck(const uint8_t *r) {
  static const uint8_t ACK[6] = {0x00, 0x00, 0xFF, 0x00, 0xFF, 0x00};  // the ACK frame
  return pn532Ready(r) && memcmp(r + 1, ACK, sizeof ACK) == 0;
}

// An answer: status, then 00 00 FF LEN LCS D5 <resp> data DCS, both checksums right, <resp> the command code + 1.
// Returns the data after <resp> and sets n to its length, or null. `max` is how many bytes of frame were read. A frame
// longer than that (a card's long ATS) fails unless `clipped` is given: then the header is still checked, the data
// checksum is not, n is what fits and *clipped is true.
static inline const uint8_t *pn532Answer(const uint8_t *r, uint8_t max, uint8_t resp, uint8_t &n, bool *clipped = nullptr) {
  if (!pn532Ready(r) || max < 9) return nullptr;
  const uint8_t *f = r + 1;  // the frame
  if (f[0] != 0x00 || f[1] != 0x00 || f[2] != 0xFF) return nullptr;
  if (clipped) *clipped = false;
  uint8_t len = f[3];
  if ((uint8_t)(len + f[4]) != 0 || len < 2 || f[5] != 0xD5 || f[6] != resp) return nullptr;
  if (len + 7 > max) {
    if (!clipped) return nullptr;
    *clipped = true;
    n = (uint8_t)(max - 7);
    return f + 7;
  }
  uint8_t sum = 0;  // D5, <resp>, data and DCS add up to 0
  for (int i = 0; i <= len; i++) sum = (uint8_t)(sum + f[5 + i]);
  if (sum != 0) return nullptr;
  n = (uint8_t)(len - 2);
  return f + 7;
}

// InListPassiveTarget (106 kbps type A) data: NbTg, Tg, SENS_RES (2), SEL_RES, NFCIDLength, NFCID. False when there is
// no target or no usable id; else the id (up to 10 bytes) in uid and its length.
static inline bool pn532Uid(const uint8_t *d, uint8_t n, uint8_t *uid, uint8_t &uidLen) {
  if (n < 6 || d[0] == 0) return false;
  uint8_t len = d[5];
  if (len < 1 || len > 10 || n < 6 + len) return false;
  memcpy(uid, d + 6, len);
  uidLen = len;
  return true;
}

// Lets a tag through once per presentation: when it appears, when it is another one, or after `gapMs` without it.
struct TagGate {
  uint8_t uid[10];    // the id seen last
  uint8_t len = 0;    // its length
  uint32_t seen = 0;  // when it was seen last
  bool any = false;   // a tag was seen at all
  bool report(const uint8_t *id, uint8_t n, uint32_t now, uint32_t gapMs = 1000) {
    bool fresh = !any || n != len || memcmp(id, uid, n) != 0 || now - seen >= gapMs;
    memcpy(uid, id, n);
    len = n;
    seen = now;
    any = true;
    return fresh;
  }
};

// The id as lowercase hex without separators, for the "TAG" line; out needs 2 * n + 1 bytes.
static inline void pn532Hex(const uint8_t *id, uint8_t n, char *out) {
  static const char DIGITS[] = "0123456789abcdef";  // lowercase
  for (uint8_t i = 0; i < n; i++) {
    *out++ = DIGITS[id[i] >> 4];
    *out++ = DIGITS[id[i] & 15];
  }
  *out = 0;
}
