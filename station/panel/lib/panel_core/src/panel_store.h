// The stored Wi-Fi set-up of the intake panel, written all or none. No Arduino headers, so the host tests run it
// against a fake store that fails on demand; src/panel_net.h backs KvStore with NVS.
//
// There are two slots of keys ("a_ssid"... and "b_ssid"...) and a marker "act" naming the live one. A save writes the
// whole new set into the other slot and moves the marker last, in one NVS write, so a save that fails anywhere leaves
// the old set live. A clear moves the marker to "n" (none) first and then erases both slots: after a failed clear
// nothing is stored (or, if the marker write itself failed, still the old set), and the caller is told.
#pragma once
#include <stddef.h>
#include <stdint.h>
#include "panel_cfg.h"

namespace panel {

// Bytes under a key, as the flash offers them. Each call is one write or erase that happens or does not.
struct KvStore {
  virtual ~KvStore() {}
  virtual bool put(const char *key, const uint8_t *data, size_t len) = 0;  // true when all len bytes were written
  virtual size_t get(const char *key, uint8_t *buf, size_t cap) = 0;       // bytes read, 0 when absent
  virtual bool has(const char *key) = 0;
  virtual bool remove(const char *key) = 0;                                // true when the key is gone afterwards
};

// Reads the live set into `s`. False, with `s` cleared, when the marker names no slot.
bool loadSettings(KvStore &kv, Settings &s);

// True only when the whole of `s` is stored (the panel answers OK after this, not before). A set with neither a network
// nor a station is a clear. On false the store holds the old set or nothing.
bool storeSettings(KvStore &kv, const Settings &s);

}  // namespace panel
