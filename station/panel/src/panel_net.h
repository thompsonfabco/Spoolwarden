// The panel's Wi-Fi side on the real hardware: panel::LinkIo (Wi-Fi station, a TLS client with the certificate pinned
// by its fingerprint, a name lookup that can be given up on), the stored settings in NVS, and the task that steps the
// link state machine (lib/panel_core/src/panel_link.h). The radio stays off until settings are stored.
//
// Why a task and not loop(): a TLS handshake is some 0.3 s of CPU on a C3 and up to 3 s of waiting on a bad network,
// and loop() also runs the buttons, the lamps, the NFC reader and the display. The task owns every Wi-Fi and TLS
// object; loop() talks to it only through two byte rings (panel::ByteRing) and never waits for it.
#pragma once
#include <Arduino.h>
#include <WiFi.h>
#include <NetworkClientSecure.h>
#include <Preferences.h>
#include <memory>
#include "panel_link.h"
#include "panel_store.h"

namespace panelnet {

// ---------- stored settings (NVS namespace "panel"; the program-only update leaves it alone) ----------
// panel::KvStore over NVS, open for as long as the object lives.
class NvsStore : public panel::KvStore {
 public:
  // Opening read-only fails on a panel that never stored anything.
  explicit NvsStore(bool readOnly) : open_(prefs_.begin("panel", readOnly)) {}
  ~NvsStore() {
    if (open_) prefs_.end();
  }
  bool isOpen() const { return open_; }

  bool put(const char *key, const uint8_t *data, size_t len) override {
    return open_ && prefs_.putBytes(key, data, len) == len;
  }
  size_t get(const char *key, uint8_t *buf, size_t cap) override { return has(key) ? prefs_.getBytes(key, buf, cap) : 0; }
  bool has(const char *key) override { return open_ && prefs_.isKey(key); }
  bool remove(const char *key) override { return open_ && prefs_.remove(key); }

 private:
  Preferences prefs_;  // the namespace
  bool open_;          // it could be opened
};

static bool loadSettings(panel::Settings &s) {
  NvsStore kv(true);
  s.clear();
  if (!kv.isOpen()) return false;
  panel::loadSettings(kv, s);
  return true;
}

// True only when every value was stored; a false leaves the old set or nothing.
static bool storeSettings(const panel::Settings &s) {
  NvsStore kv(false);
  return kv.isOpen() && panel::storeSettings(kv, s);
}

// ---------- the world, as panel::LinkIo ----------
// NetworkClientSecure uses the connect timeout for writes too; a write is bounded by 1 s, the connect by 2 s, so the
// socket's timeout is made writable.
struct Tls : NetworkClientSecure {
  void writeBoundMs(unsigned long ms) { sslclient->socket_timeout = ms; }
};

// A name lookup that can be abandoned: lwIP's resolver has no timeout of its own, so it runs in a short task of its own
// and the state machine stops waiting for it. At most one such task runs at a time; an address needs none.
class Lookup {
 public:
  void start(const char *host) {
    generation_ = generation_ + 1;  // whatever is still running is abandoned
    if (ip_.fromString(host)) {
      state_ = panel::LookupState::Done;
      return;
    }
    state_ = panel::LookupState::Pending;
    if (running_) {  // the last one is still stuck: fail, back off
      state_ = panel::LookupState::Failed;
      return;
    }
    strncpy(host_, host, sizeof host_ - 1);
    running_ = true;
    if (xTaskCreate(run, "dns", 4096, this, uxTaskPriorityGet(nullptr), nullptr) != pdPASS) {
      running_ = false;
      state_ = panel::LookupState::Failed;
    }
  }
  panel::LookupState state() const { return state_; }
  const IPAddress &ip() const { return ip_; }  // once Done

 private:
  static void run(void *arg) {
    Lookup *self = (Lookup *)arg;
    uint32_t mine = self->generation_;
    IPAddress found;
    bool ok = Network.hostByName(self->host_, found) == 1;
    if (self->generation_ == mine) {  // an abandoned lookup's answer is dropped
      self->ip_ = found;
      self->state_ = ok ? panel::LookupState::Done : panel::LookupState::Failed;
    }
    self->running_ = false;
    vTaskDelete(nullptr);
  }

  volatile uint32_t generation_ = 0;                                  // counts the lookups asked for
  volatile panel::LookupState state_ = panel::LookupState::Pending;  // of the latest one
  volatile bool running_ = false;                                     // a lookup task exists
  char host_[panel::MAX_ADDR + 1] = "";                               // the name it resolves
  IPAddress ip_;                                                      // the answer
};

class ArduinoIo : public panel::LinkIo {
 public:
  uint32_t now() override { return millis(); }

  void wifiBegin(const panel::Settings &s) override {
    char ssid[panel::MAX_SSID + 1] = {}, pass[panel::MAX_PASS + 1] = {};
    memcpy(ssid, s.ssid, s.ssidLen);
    memcpy(pass, s.pass, s.passLen);
    WiFi.persistent(false);  // the password lives in the panel's own namespace only
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.setSleep(false);  // mains powered: modem sleep would hold frames back by a DTIM interval (speech)
    WiFi.begin(ssid, s.passLen ? pass : nullptr);
    memset(pass, 0, sizeof pass);
  }
  void wifiStop() override {
    close();
    WiFi.disconnect(true, false);
    WiFi.mode(WIFI_OFF);
  }
  bool wifiConnected() override { return WiFi.status() == WL_CONNECTED; }

  void lookupStart(const char *host) override { lookup_.start(host); }
  panel::LookupState lookupPoll() override { return lookup_.state(); }

  bool tcpConnect(uint16_t port, uint32_t timeoutMs) override {
    close();
    tls_.reset(new Tls());
    tls_->setInsecure();    // no chain check: the station's certificate is self-signed, and the pin is the check
    tls_->setPlainStart();  // connect now, handshake in tlsHandshake(), so that each has its own bound
    return tls_->connect(lookup_.ip(), port, (int32_t)timeoutMs) == 1;
  }
  bool tlsHandshake(uint32_t timeoutMs) override {
    if (!tls_) return false;
    tls_->setHandshakeTimeout((timeoutMs + 999) / 1000);  // seconds
    if (!tls_->startTLS()) return false;
    tls_->writeBoundMs(panel::WRITE_MS);
    return true;
  }
  bool peerFingerprint(uint8_t sha256[32]) override { return tls_ && tls_->getFingerprintSHA256(sha256); }
  bool write(const uint8_t *p, size_t n, uint32_t timeoutMs) override {
    if (!tls_) return false;
    tls_->writeBoundMs(timeoutMs);
    return tls_->write(p, n) == n;
  }
  int read(uint8_t *p, size_t n) override {
    if (!tls_) return -1;
    int waiting = tls_->available();  // does not wait
    if (waiting > 0) {
      int got = tls_->read(p, n < (size_t)waiting ? n : (size_t)waiting);
      if (got > 0) return got;
    }
    return tls_->connected() ? 0 : -1;
  }
  void close() override { tls_.reset(); }

 private:
  std::unique_ptr<Tls> tls_;  // the connection, when there is one
  Lookup lookup_;             // the station's address
};

static ArduinoIo io;  // the one world the link task runs in

static void linkTask(void *arg) {
  panel::Link *link = (panel::Link *)arg;
  for (;;) {
    link->step(io);
    vTaskDelay(1);  // one tick (10 ms): the loop's lines go out and the station's lines come in at that pace
  }
}

// Starts the task once, at loop()'s priority (one below the speech task's): a handshake never preempts the speech.
static void startLinkTask(panel::Link &link) {
  static bool started = false;
  if (started) return;
  started = true;
  xTaskCreate(linkTask, "link", 12288, &link, uxTaskPriorityGet(nullptr), nullptr);
}

}  // namespace panelnet
