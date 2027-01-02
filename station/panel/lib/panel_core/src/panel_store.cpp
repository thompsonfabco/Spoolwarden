#include "panel_store.h"
#include <stdio.h>
#include <string.h>

namespace panel {

static const char *const MARKER = "act";  // holds 'a' or 'b', the live slot; anything else means none

// A slot's keys, in the order they are written.
enum Field : uint8_t { SSID, PASS, ADDR, PORT, FP, TOKEN, FIELD_COUNT };
static const char *const NAMES[FIELD_COUNT] = {"ssid", "pass", "addr", "port", "fp", "token"};  // their key names

// One field of one slot as a key, "<slot>_<name>".
struct Key {
  char text[16];  // the key
  Key(char slot, Field field) { snprintf(text, sizeof text, "%c_%s", slot, NAMES[field]); }
};

// 'a', 'b', or 0 when the marker names neither.
static char liveSlot(KvStore &kv) {
  uint8_t mark = 0;
  if (kv.get(MARKER, &mark, 1) != 1) return 0;
  return mark == 'a' || mark == 'b' ? (char)mark : 0;
}

bool loadSettings(KvStore &kv, Settings &s) {
  s.clear();
  char slot = liveSlot(kv);
  if (!slot) return false;
  auto read = [&](Field field, void *into, size_t cap) { return kv.get(Key(slot, field).text, (uint8_t *)into, cap); };
  s.ssidLen = (uint8_t)read(SSID, s.ssid, sizeof s.ssid);
  s.hasWifi = s.ssidLen > 0;
  s.passLen = (uint8_t)read(PASS, s.pass, sizeof s.pass);

  // The station's four values count only when all of them are whole.
  Settings link;
  uint8_t port[2] = {};
  size_t addrLen = read(ADDR, link.addr, MAX_ADDR);
  size_t fpLen = read(FP, link.fp, FP_HEX);
  size_t tokenLen = read(TOKEN, link.token, TOKEN_HEX);
  if (read(PORT, port, sizeof port) == sizeof port) link.port = (uint16_t)(port[0] | port[1] << 8);  // little-endian
  s.hasLink = addrLen > 0 && fpLen == FP_HEX && tokenLen == TOKEN_HEX && link.port != 0;
  if (s.hasLink) {
    memcpy(s.addr, link.addr, sizeof s.addr);
    memcpy(s.fp, link.fp, sizeof s.fp);
    memcpy(s.token, link.token, sizeof s.token);
    s.port = link.port;
  }
  return true;
}

// Erases a key if it is there.
static bool erase(KvStore &kv, const char *key) { return !kv.has(key) || kv.remove(key); }

// Erases a whole slot; false if any erase failed (the others are still tried).
static bool eraseSlot(KvStore &kv, char slot) {
  bool ok = true;
  for (int f = 0; f < FIELD_COUNT; f++)
    if (!erase(kv, Key(slot, (Field)f).text)) ok = false;
  return ok;
}

static bool clearSettings(KvStore &kv) {
  const uint8_t none = 'n';
  // the marker first, so that a failure part way leaves nothing usable
  if ((liveSlot(kv) || kv.has(MARKER)) && !kv.put(MARKER, &none, 1)) return false;  // nothing changed: the old set
  bool a = eraseSlot(kv, 'a');
  bool b = eraseSlot(kv, 'b');
  return a && b;
}

bool storeSettings(KvStore &kv, const Settings &s) {
  if (!s.hasWifi && !s.hasLink) return clearSettings(kv);
  const char old = liveSlot(kv);
  const char slot = old == 'a' ? 'b' : 'a';
  const uint8_t port[2] = {(uint8_t)(s.port & 0xff), (uint8_t)(s.port >> 8)};
  // what each field is to hold; length 0: the field is not to exist
  struct Value {
    const void *data;  // the bytes
    size_t len;        // how many
  } values[FIELD_COUNT] = {
      {s.ssid, s.hasWifi ? s.ssidLen : 0u},
      {s.pass, s.hasWifi ? s.passLen : 0u},
      {s.addr, s.hasLink ? strlen(s.addr) : 0},
      {port, s.hasLink ? sizeof port : 0},
      {s.fp, s.hasLink ? strlen(s.fp) : 0},
      {s.token, s.hasLink ? strlen(s.token) : 0},
  };
  for (int f = 0; f < FIELD_COUNT; f++) {
    Key key(slot, (Field)f);
    bool ok = values[f].len ? kv.put(key.text, (const uint8_t *)values[f].data, values[f].len) : erase(kv, key.text);
    if (!ok) return false;  // the live slot was not touched
  }
  const uint8_t mark = (uint8_t)slot;
  if (!kv.put(MARKER, &mark, 1)) return false;  // the move is the last write: failing it leaves the old set live
  if (old) eraseSlot(kv, old);                  // the old password is not kept; a failure here only costs flash
  return true;
}

}  // namespace panel
