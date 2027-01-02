// Shared by the host tests: a network and clock the link can be driven with, a key store that fails on demand, the
// helpers that make a set-up the way the station does (by its CFG lines), an I2C bus with chips behind it and a display.
#pragma once
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <map>
#include <string>
#include <vector>
#include <unity.h>
#include "panel_cfg.h"
#include "panel_i2c.h"
#include "panel_link.h"
#include "panel_screen.h"
#include "panel_store.h"

// ---------- the clock: start points for every timer test, two of them close to the 2^32 ms wrap ----------
static const uint32_t STARTS[] = {1000, 0xFFFFFFF0u, 0xFFFFE000u};  // plain, wraps at once, wraps during a long wait

// A label for a failing row of a table: the text and one number. Valid until the next call.
static inline const char *at(const char *text, unsigned long n) {
  static char label[400];  // the latest label
  snprintf(label, sizeof label, "%s [%lu]", text, n);
  return label;
}

// ---------- set-up lines ----------
static const char *const TOKEN = "00112233445566778899aabbccddeeff";  // the token the test station hands out
static const char *const FP =
    "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f";  // of a certificate hashing to 0, 1, ... 31
static const char *const WIFI_LINE = "CFG WIFI 486f6d65 70617373776f7264";  // network "Home", password "password"

static inline std::string linkLine(const char *addr, const char *port, const char *fp, const char *token) {
  return std::string("CFG LINK ") + addr + " " + port + " " + fp + " " + token;
}
static inline std::string repeat(char c, size_t n) { return std::string(n, c); }

static inline panel::Settings setUp_(const char *wifi, const std::string &link) {
  panel::Settings s;
  if (wifi) TEST_ASSERT_TRUE_MESSAGE(panel::cfgParse(wifi, s).ok, wifi);
  if (!link.empty()) TEST_ASSERT_TRUE_MESSAGE(panel::cfgParse(link.c_str(), s).ok, link.c_str());
  return s;
}
static inline panel::Settings fullSettings() { return setUp_(WIFI_LINE, linkLine("station.lan", "8443", FP, TOKEN)); }

// Every field of two sets, as the panel would use them.
static inline bool same(const panel::Settings &a, const panel::Settings &b) {
  return a.hasWifi == b.hasWifi && a.hasLink == b.hasLink && a.ssidLen == b.ssidLen && a.passLen == b.passLen &&
         memcmp(a.ssid, b.ssid, a.ssidLen) == 0 && memcmp(a.pass, b.pass, a.passLen) == 0 &&
         strcmp(a.addr, b.addr) == 0 && a.port == b.port && strcmp(a.fp, b.fp) == 0 && strcmp(a.token, b.token) == 0;
}

// ---------- the flash ----------
struct FakeStore : panel::KvStore {
  std::map<std::string, std::string> data;  // what the flash holds
  int writes = 0;                           // puts and removes asked for so far
  int failAt = -1;                          // the write (counted from 0) that fails; -1: none
  bool powerCut = false;                    // the failing write and every one after it never happen

  void arm(int n, bool cut) { writes = 0; failAt = n; powerCut = cut; }
  bool refuse() {
    int n = writes++;
    return failAt >= 0 && (powerCut ? n >= failAt : n == failAt);
  }
  bool put(const char *key, const uint8_t *v, size_t len) override {
    if (refuse()) return false;
    data[key] = std::string((const char *)v, len);
    return true;
  }
  size_t get(const char *key, uint8_t *buf, size_t cap) override {
    auto it = data.find(key);
    if (it == data.end() || it->second.size() > cap) return 0;  // as NVS: a value that does not fit is not read
    memcpy(buf, it->second.data(), it->second.size());
    return it->second.size();
  }
  bool has(const char *key) override { return data.count(key) != 0; }
  bool remove(const char *key) override {
    if (refuse()) return false;
    data.erase(key);
    return true;
  }
};

// ---------- the network and the clock, as the link sees them ----------
struct FakeNet : panel::LinkIo {
  uint32_t t = 1000;                                   // now, ms
  bool wifi = true;                                    // the network is joined
  panel::LookupState lookup = panel::LookupState::Done;  // what a lookup comes to
  bool tcpOk = true, tlsOk = true, shaOk = true, writeOk = true;  // whether each call succeeds
  bool stationClosed = false;                          // reads report the connection closed once `in` is empty
  bool slow = false;                                   // each waiting call takes all of the time it is given
  uint8_t sha[32];                                     // what the station's certificate hashes to
  std::string in;                                      // bytes the station has sent and the link not yet read
  std::string out;                                     // bytes the link has written
  std::string host;                                    // last name looked up
  uint16_t port = 0;                                   // last port dialled
  int begins = 0, stops = 0, lookups = 0, connects = 0, handshakes = 0, closes = 0, writes = 0;  // calls made
  int checks = 0;                                      // times the certificate was asked for
  int checksAtFirstWrite = -1;                         // `checks` when the first byte went out
  uint32_t connectBound = 0, tlsBound = 0, writeBound = 0;  // the longest wait asked of each call

  FakeNet() {
    for (int i = 0; i < 32; i++) sha[i] = (uint8_t)i;
  }
  uint32_t now() override { return t; }
  void wifiBegin(const panel::Settings &) override { begins++; }
  void wifiStop() override { stops++; }
  bool wifiConnected() override { return wifi; }
  void lookupStart(const char *h) override { lookups++; host = h; }
  panel::LookupState lookupPoll() override { return lookup; }
  bool tcpConnect(uint16_t p, uint32_t ms) override {
    connects++;
    port = p;
    if (ms > connectBound) connectBound = ms;
    if (slow) t += ms;
    return tcpOk;
  }
  bool tlsHandshake(uint32_t ms) override {
    handshakes++;
    if (ms > tlsBound) tlsBound = ms;
    if (slow) t += ms;
    return tlsOk;
  }
  bool peerFingerprint(uint8_t out32[32]) override {
    checks++;
    memcpy(out32, sha, 32);
    return shaOk;
  }
  bool write(const uint8_t *p, size_t n, uint32_t ms) override {
    if (ms > writeBound) writeBound = ms;
    if (slow) t += ms;
    if (checksAtFirstWrite < 0) checksAtFirstWrite = checks;
    writes++;
    if (!writeOk) return false;
    out.append((const char *)p, n);
    return true;
  }
  int read(uint8_t *p, size_t n) override {
    if (in.empty()) return stationClosed ? -1 : 0;
    if (n > in.size()) n = in.size();
    memcpy(p, in.data(), n);
    in.erase(0, n);
    return (int)n;
  }
  void close() override { closes++; }
};

// ---------- the I2C bus and the chips behind it ----------
// A chip at one address. `life` counts the transactions it still takes part in before it stops answering (unplugged).
struct FakeChip {
  bool present = true;  // it is plugged in
  int life = -1;        // transactions left; -1: no end
  int used = 0;         // transactions it answered
  virtual ~FakeChip() {}
  bool alive() {
    if (!present || life == 0) return false;
    if (life > 0) life--;
    used++;
    return true;
  }
  virtual bool write(const uint8_t *data, size_t n, uint32_t now) = 0;  // false: not acknowledged
  virtual bool read(uint8_t *data, size_t n, uint32_t now) = 0;         // false: the bytes did not come
};

struct FakeBus : panel::I2cBus {
  uint32_t t = 1000;                  // now, ms
  std::map<uint8_t, FakeChip *> chips;  // what is on the bus, by address
  int calls = 0;                      // writes and reads asked for
  uint32_t waited = 0;                // ms spent blocking in wait()

  FakeChip *chip(uint8_t addr) {
    auto it = chips.find(addr);
    return it == chips.end() ? nullptr : it->second;
  }
  bool write(uint8_t addr, const uint8_t *data, size_t n, bool = true) override {
    calls++;
    FakeChip *c = chip(addr);
    return c && c->alive() && c->write(data, n, t);
  }
  bool read(uint8_t addr, uint8_t *data, size_t n) override {
    calls++;
    FakeChip *c = chip(addr);
    return c && c->alive() && c->read(data, n, t);
  }
  uint32_t now() override { return t; }
  void wait(uint32_t ms) override {
    t += ms;
    waited += ms;
  }
};

// ---------- the display ----------
// One picture as it was drawn.
struct Picture {
  std::string title;    // the big line
  std::string body[4];  // rows 1-4
  std::string air;      // the bottom line
};

struct FakeOled : panel::Oled {
  bool present = true;        // it is plugged in
  int probes = 0;             // times it was asked whether it answers
  int starts = 0;             // times it was set up
  std::vector<Picture> drawn;  // every picture, oldest first
  bool answers() override {
    probes++;
    return present;
  }
  void start() override { starts++; }
  void draw(const panel::ScreenView &v) override {
    drawn.push_back(Picture{v.title, {v.body[0], v.body[1], v.body[2], v.body[3]}, v.air});
  }
};
