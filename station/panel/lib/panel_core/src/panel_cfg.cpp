#include "panel_cfg.h"
#include <stdio.h>
#include <string.h>

namespace panel {

static const size_t MAX_WORDS = 6;  // the most words a set-up line has: CFG LINK and its four fields

LineReader::Event LineReader::feed(char c) {
  if (c != '\n' && c != '\r') {
    if (len < MAX_LINE && !overflow) buf[len++] = c;
    else overflow = true;
    return None;
  }
  Event e = overflow ? TooLong : len ? Line : None;
  if (e == Line) buf[len] = 0;
  len = 0;
  overflow = false;
  return e;
}

// The value of a hex digit, or -1.
static int digit(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;
  if (c >= 'A' && c <= 'F') return c - 'A' + 10;
  return -1;
}

static bool isHex(const char *s) {
  while (*s && digit(*s) >= 0) s++;
  return !*s;
}

// A field sent as hex, of min..max bytes, into `out`. Returns null, or the reason: "hex" for text that is not whole
// bytes in hex, else `range`.
static const char *hexBytes(const char *text, uint8_t *out, uint8_t &len, size_t min, size_t max, const char *range) {
  size_t chars = strlen(text);
  if (chars % 2 || !isHex(text)) return "hex";
  size_t bytes = chars / 2;
  if (bytes < min || bytes > max) return range;
  for (size_t i = 0; i < bytes; i++) out[i] = (uint8_t)(digit(text[2 * i]) << 4 | digit(text[2 * i + 1]));
  len = (uint8_t)bytes;
  return nullptr;
}

// A field of exactly n hex digits, copied in lower case. False when it is anything else.
static bool hexText(const char *text, char *out, size_t n) {
  if (strlen(text) != n || !isHex(text)) return false;
  for (size_t i = 0; i < n; i++) out[i] = "0123456789abcdef"[digit(text[i])];
  out[n] = 0;
  return true;
}

// CFG WIFI <ssid hex> <password hex, or - for an open network>. Returns null or the reason.
static const char *readWifi(char *const *word, size_t words, Settings &s) {
  if (words < 3) return "ssid";
  if (const char *err = hexBytes(word[2], s.ssid, s.ssidLen, 1, MAX_SSID, "ssid")) return err;
  if (words < 4) return "password";
  if (strcmp(word[3], "-") == 0) s.passLen = 0;
  // a 64-digit raw key is over MAX_PASS bytes: not taken
  else if (const char *err = hexBytes(word[3], s.pass, s.passLen, MIN_PASS, MAX_PASS, "password")) return err;
  if (words > 4) return "password";  // more fields than the line has: not understood in full
  s.hasWifi = true;
  return nullptr;
}

// 1-65535 in at most five decimal digits, else 0.
static uint16_t readPort(const char *text) {
  size_t n = strlen(text);
  if (n > 5 || strspn(text, "0123456789") != n) return 0;
  uint32_t port = 0;
  for (size_t i = 0; i < n; i++) port = port * 10 + (uint32_t)(text[i] - '0');
  return port <= 65535 ? (uint16_t)port : 0;
}

static bool isAddress(const char *text) {
  size_t n = strlen(text);
  if (n > MAX_ADDR) return false;
  for (size_t i = 0; i < n; i++)
    if ((unsigned char)text[i] < 0x21 || (unsigned char)text[i] > 0x7e) return false;  // printable, no space
  return n > 0;
}

// CFG LINK <address> <port> <fingerprint 64 hex> <token 32 hex>. Returns null or the reason.
static const char *readLink(char *const *word, size_t words, Settings &s) {
  if (words < 3 || !isAddress(word[2])) return "address";
  if (words < 4 || !(s.port = readPort(word[3]))) return "port";
  if (words < 5 || !hexText(word[4], s.fp, FP_HEX)) return "fingerprint";
  if (words < 6 || !hexText(word[5], s.token, TOKEN_HEX)) return "token";
  if (words > 6) return "token";  // more fields than the line has
  strcpy(s.addr, word[2]);
  s.hasLink = true;
  return nullptr;
}

CfgResult cfgParse(const char *line, Settings &out) {
  CfgResult r;
  if (strncmp(line, "CFG", 3) != 0 || (line[3] != ' ' && line[3] != 0)) return r;
  r.isCfg = true;
  if (strlen(line) > MAX_LINE) {
    r.err = "long";
    return r;
  }
  char copy[MAX_LINE + 1];  // cut into words in place
  strcpy(copy, line);
  char *word[MAX_WORDS] = {};
  size_t words = 0;  // all of them are counted, the first MAX_WORDS are kept
  char *rest = nullptr;
  for (char *w = strtok_r(copy, " ", &rest); w; w = strtok_r(nullptr, " ", &rest), words++)
    if (words < MAX_WORDS) word[words] = w;

  Settings next = out;  // `out` changes only once the whole line was understood
  const char *err = "cfg";
  if (words >= 2) {
    if (strcmp(word[1], "WIFI") == 0) err = readWifi(word, words, next);
    else if (strcmp(word[1], "LINK") == 0) err = readLink(word, words, next);
    else if (strcmp(word[1], "CLEAR") == 0 && words == 2) {
      next.clear();
      err = nullptr;
    }
  }
  if (err) {
    r.err = err;
    return r;
  }
  out = next;
  r.ok = true;
  return r;
}

// snprintf's result as the length actually written.
static size_t written(int w, size_t n) { return w < 0 ? 0 : (size_t)w < n ? (size_t)w : n - 1; }

size_t cfgReply(bool ok, const char *err, char *out, size_t n) {
  return written(ok ? snprintf(out, n, "OK") : snprintf(out, n, "ERR %s", err), n);
}

bool fingerprintMatches(const char *hex, const uint8_t sha[32]) {
  if (strlen(hex) != FP_HEX || !isHex(hex)) return false;
  uint8_t diff = 0;  // every byte is compared, wherever the first difference is
  for (size_t i = 0; i < FP_HEX / 2; i++) diff |= (uint8_t)((digit(hex[2 * i]) << 4 | digit(hex[2 * i + 1])) ^ sha[i]);
  return diff == 0;
}

size_t helloLine(char *out, size_t n, const char *version, const char *token) {
  return written(snprintf(out, n, "HELLO intake-panel %s esp32c3%s%s", version, token ? " " : "", token ? token : ""), n);
}

const char *refusedReason(const char *line) {
  return strncmp(line, "REFUSED ", 8) == 0 ? line + 8 : nullptr;
}

}  // namespace panel
