// The panel's Wi-Fi link to the station service as a state machine: join the
// network, dial the station's TLS port, check the certificate's fingerprint BEFORE anything is sent, say
// "HELLO intake-panel <version> esp32c3 <token>", then carry the panel's lines both ways and send "K" when idle.
// No Arduino headers: every wait goes through LinkIo with its bound passed in, so the host tests (test/test_link)
// can check that no step ever asks for more than its bound, and what is (not) sent on a wrong certificate.
//
// The machine is stepped by one task (src/panel_net.h); it never blocks longer than one LinkIo call, and each call is
// given the bound below. The panel's loop() talks to it only through two byte rings.
#pragma once
#include <atomic>
#include <stddef.h>
#include <stdint.h>
#include "panel_cfg.h"
#include "panel_ring.h"

namespace panel {

// ---- the timings (ms) ----
static const uint32_t LOOKUP_MS = 2000;       // a name lookup
static const uint32_t CONNECT_MS = 2000;      // the TCP connect
static const uint32_t HANDSHAKE_MS = 3000;    // the TLS handshake (the station allows 5 s for the first line)
static const uint32_t WRITE_MS = 1000;        // one write
static const uint32_t HELLO_REPLY_MS = 5000;  // after the HELLO, the station's first bytes
static const uint32_t KEEPALIVE_MS = 500;     // K when nothing else was sent for this long
static const uint32_t SILENCE_MS = 5000;      // nothing heard from the station for this long: the link is over
static const uint32_t REFUSED_LONG_MS = 30000;  // after REFUSED usb or REFUSED token
static const uint32_t REFUSED_BUSY_MS = 2000;   // after REFUSED busy
static const uint32_t BACKOFF_MAX_MS = 15000;  // the longest wait before a redial
static const uint32_t WIFI_STALL_MS = 10000;  // joining for this long without success: "no network"
static const uint32_t WIFI_RETRY_MS = 20000;  // begin the join again this often while it has not succeeded

// After the nth failed connection in a row (n >= 1): 1, 2, 4, 8, then 15 s.
uint32_t backoffMs(uint32_t failures);

enum class LookupState : uint8_t { Pending, Done, Failed };

// What the machine needs from the world. Every call that can wait takes its bound; none may take longer.
struct LinkIo {
  virtual ~LinkIo() {}
  virtual uint32_t now() = 0;                                   // ms, wraps at 2^32
  virtual void wifiBegin(const Settings &s) = 0;                // start (or restart) joining; does not wait
  virtual void wifiStop() = 0;                                  // radio off
  virtual bool wifiConnected() = 0;
  virtual void lookupStart(const char *host) = 0;               // does not wait
  virtual LookupState lookupPoll() = 0;                         // does not wait
  virtual bool tcpConnect(uint16_t port, uint32_t timeoutMs) = 0;     // to the looked-up address
  virtual bool tlsHandshake(uint32_t timeoutMs) = 0;
  virtual bool peerFingerprint(uint8_t sha256[32]) = 0;         // of the station's certificate
  virtual bool write(const uint8_t *p, size_t n, uint32_t timeoutMs) = 0;  // all n bytes or false
  virtual int read(uint8_t *p, size_t n) = 0;                   // does not wait: bytes, 0 none, -1 closed
  virtual void close() = 0;
};

enum class Phase : uint8_t {
  Off,         // no Wi-Fi settings (or cleared): the radio is not used
  UsbWins,     // a station is talking to the panel over USB: no Wi-Fi link
  Joining,     // joining the Wi-Fi network
  Waiting,     // between two attempts (a backoff or a refusal's wait)
  Resolving, Connecting, Handshaking,
  Hello,       // HELLO sent, the station's answer not yet seen
  Up,
};

// Why the last attempt ended (for the display and the tests).
enum class Why : uint8_t {
  None, NoRoute, NoConnect, NoHandshake, WrongCert, WriteFailed, Silent, Closed,
  RefusedUsb, RefusedToken, RefusedBusy, RefusedOther,
};

class Link {
 public:
  Link(ByteRing<4096> &rx, ByteRing<1024> &tx, const char *version) : rx_(rx), tx_(tx), version_(version) {}

  // The main loop's side (another task than step()'s): the latest settings, and whether USB is carrying the panel.
  void configure(const Settings &s) {  // a seqlock: the count is odd while the settings are being written
    uint32_t count = cfgCount_.load(std::memory_order_relaxed);
    cfgCount_.store(count + 1, std::memory_order_relaxed);
    std::atomic_thread_fence(std::memory_order_release);
    pending_ = s;
    cfgCount_.store(count + 2, std::memory_order_release);
  }
  void setUsbActive(bool on) { usb_.store(on, std::memory_order_relaxed); }

  // One pass: at most one LinkIo call that waits (each with its bound), plus the ones that do not.
  void step(LinkIo &io);

  Phase phase() const { return phase_; }
  Why why() const { return why_; }
  bool up() const { return phase_ == Phase::Up; }
  uint32_t upCount() const { return upCount_; }  // how many times the link has come up
  bool wifiJoined() const { return joined_; }
  bool wifiStalled() const { return stalled_; }  // joining for WIFI_STALL_MS or more without success
  bool wrongCert() const { return certBad_; }    // the last certificate seen was not the pinned one
  bool configured() const { return cfg_.configured(); }
  const Settings &settings() const { return cfg_; }
  uint32_t failures() const { return failures_; }
  uint32_t waitUntil() const { return waitFrom_ + waitMs_; }

 private:
  static const size_t REPLY_MAX = 40;  // how much of the station's first line is looked at

  void takeSettings(LinkIo &io, uint32_t now);
  void go(Phase p, uint32_t now) {
    phase_ = p;
    phaseAt_ = now;
  }
  void join(uint32_t now);
  void joinStep(LinkIo &io, uint32_t now);
  void waitStep(LinkIo &io, uint32_t now);
  void resolveStep(LinkIo &io, uint32_t now);
  void connectStep(LinkIo &io);
  void handshakeStep(LinkIo &io);
  void sayHello(LinkIo &io);
  void replyStep(LinkIo &io);
  void refused(LinkIo &io);
  void upStep(LinkIo &io);
  bool send(LinkIo &io, const uint8_t *data, size_t n);
  void retryLater(LinkIo &io, Why why, uint32_t waitMs);
  void fail(LinkIo &io, Why why);
  void drop(LinkIo &io, Why why, uint32_t waitMs);

  ByteRing<4096> &rx_;                 // the station's bytes, for the main loop
  ByteRing<1024> &tx_;                 // the main loop's lines, for the station
  const char *version_;                // the firmware version, for the HELLO
  Settings cfg_;                       // the settings in use
  Settings pending_;                   // the settings configure() wrote
  std::atomic<uint32_t> cfgCount_{0};  // the seqlock's count
  uint32_t cfgSeen_ = 0;               // the count of the settings in use
  std::atomic<bool> usb_{false};       // USB is carrying the panel
  Phase phase_ = Phase::Off;           // where the link is
  Why why_ = Why::None;                // why the last attempt ended
  uint32_t phaseAt_ = 0;               // when the phase began
  uint32_t waitFrom_ = 0;              // when the latest wait between two dials began
  uint32_t waitMs_ = 0;                // and how long it is; 0: dial at once
  uint32_t failures_ = 0;              // failed connections in a row
  uint32_t upCount_ = 0;               // times the link came up
  uint32_t lastTx_ = 0;                // when something was last written
  uint32_t lastRx_ = 0;                // when something was last read
  uint32_t joinAt_ = 0;                // when joining began
  uint32_t beginAt_ = 0;               // when the join was last started
  uint32_t helloAt_ = 0;               // when the HELLO was sent
  bool helloSent_ = false;             // it was sent on this connection
  bool joined_ = false;                // the network is joined
  bool stalled_ = false;               // joining takes too long
  bool certBad_ = false;               // the certificate was not the pinned one
  bool radioOn_ = false;               // the radio was started
  uint8_t reply_[REPLY_MAX];           // the station's first bytes, until it is known whether they are a refusal
  size_t replyLen_ = 0;                // how many
};

// ---- what the OLED says while there is no station (the panel's lamps are dark) ----
// Rows as Display holds them: 0 the title (the big font), 1-4 the body (21 characters at most).
struct Screen { char rows[5][22]; };
struct NetView {
  bool configured = false;   // Wi-Fi settings are stored
  Phase phase = Phase::Off;  // what the link is doing
  Why why = Why::None;       // how the last attempt ended
  bool wifiJoined = false, wifiStalled = false, wrongCert = false;  // joined; not joining; certificate not the pinned one
  const Settings *settings = nullptr;  // for the network's name
};
// True and fills `out` when the Wi-Fi link has something to say instead of the USB texts ("Station offline",
// "Waiting for PC"); false when the panel is not set up for Wi-Fi or USB carries it.
bool netScreen(const NetView &v, Screen &out);

}  // namespace panel
