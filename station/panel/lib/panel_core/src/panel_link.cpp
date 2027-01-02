#include "panel_link.h"
#include <stdio.h>
#include <string.h>

namespace panel {

uint32_t backoffMs(uint32_t failures) {
  if (failures == 0) return 0;
  if (failures > 4) return BACKOFF_MAX_MS;
  return 1000u << (failures - 1);  // 1, 2, 4, 8 s
}

// Ends the connection and waits before the next one.
void Link::drop(LinkIo &io, Why why, uint32_t waitMs) {
  io.close();
  why_ = why;
  helloSent_ = false;
  replyLen_ = 0;
  uint32_t now = io.now();
  waitFrom_ = now;
  waitMs_ = waitMs;
  go(Phase::Waiting, now);
}

// A failed connection: the wait grows.
void Link::fail(LinkIo &io, Why why) {
  failures_++;
  drop(io, why, backoffMs(failures_));
}

// The station answered and said no: the connection worked, so the failures start over and the wait is the refusal's own.
void Link::retryLater(LinkIo &io, Why why, uint32_t waitMs) {
  failures_ = 0;
  drop(io, why, waitMs);
}

// Takes what configure() wrote: everything starts over. A write in progress is picked up by a later pass.
void Link::takeSettings(LinkIo &io, uint32_t now) {
  uint32_t count = cfgCount_.load(std::memory_order_acquire);
  if ((count & 1) || count == cfgSeen_) return;
  Settings next = pending_;
  std::atomic_thread_fence(std::memory_order_acquire);
  if (cfgCount_.load(std::memory_order_relaxed) != count) return;
  cfg_ = next;
  cfgSeen_ = count;
  io.close();
  if (radioOn_) io.wifiStop();  // new settings, new join
  radioOn_ = joined_ = stalled_ = certBad_ = helloSent_ = false;
  failures_ = 0;
  why_ = Why::None;
  replyLen_ = 0;
  go(Phase::Off, now);
}

void Link::join(uint32_t now) {
  joinAt_ = beginAt_ = now;
  stalled_ = false;
  go(Phase::Joining, now);
}

void Link::step(LinkIo &io) {
  uint32_t now = io.now();
  takeSettings(io, now);
  if (!cfg_.configured()) return;  // Off: takeSettings() stopped the radio
  if (usb_.load(std::memory_order_relaxed)) {  // USB wins: no Wi-Fi link while the station talks over the cable
    if (phase_ != Phase::UsbWins) {
      io.close();
      helloSent_ = false;
      replyLen_ = 0;
      go(Phase::UsbWins, now);
    }
    return;
  }
  if (phase_ == Phase::Off || phase_ == Phase::UsbWins) {  // to work, or back to it (the radio may be on already)
    failures_ = 0;
    waitMs_ = 0;
    join(now);
  }
  switch (phase_) {
    case Phase::Joining: joinStep(io, now); break;
    case Phase::Waiting: waitStep(io, now); break;
    case Phase::Resolving: resolveStep(io, now); break;
    case Phase::Connecting: connectStep(io); break;
    case Phase::Handshaking: handshakeStep(io); break;
    case Phase::Hello:
      if (helloSent_) replyStep(io);
      else sayHello(io);
      break;
    case Phase::Up: upStep(io); break;
    case Phase::Off:
    case Phase::UsbWins: break;  // handled above
  }
}

void Link::joinStep(LinkIo &io, uint32_t now) {
  if (!radioOn_) {
    io.wifiBegin(cfg_);
    radioOn_ = true;
    joinAt_ = beginAt_ = now;
  }
  joined_ = io.wifiConnected();
  if (joined_) {
    stalled_ = false;
    go(Phase::Waiting, now);
    return;
  }
  if (now - joinAt_ >= WIFI_STALL_MS) stalled_ = true;
  if (now - beginAt_ >= WIFI_RETRY_MS) {
    io.wifiBegin(cfg_);
    beginAt_ = now;
  }
}

void Link::waitStep(LinkIo &io, uint32_t now) {
  joined_ = io.wifiConnected();
  if (!joined_) {
    join(now);
  } else if (now - waitFrom_ >= waitMs_) {
    io.lookupStart(cfg_.addr);
    go(Phase::Resolving, now);
  }
}

void Link::resolveStep(LinkIo &io, uint32_t now) {
  LookupState found = io.lookupPoll();
  if (found == LookupState::Done) go(Phase::Connecting, now);
  else if (found == LookupState::Failed || now - phaseAt_ >= LOOKUP_MS) fail(io, Why::NoRoute);
}

void Link::connectStep(LinkIo &io) {
  if (io.tcpConnect(cfg_.port, CONNECT_MS)) go(Phase::Handshaking, io.now());
  else fail(io, Why::NoConnect);
}

// The handshake, then the pin, BEFORE anything is sent: a wrong certificate gets neither the HELLO nor the token.
void Link::handshakeStep(LinkIo &io) {
  if (!io.tlsHandshake(HANDSHAKE_MS)) {
    fail(io, Why::NoHandshake);
    return;
  }
  uint8_t sha[32];
  certBad_ = !io.peerFingerprint(sha) || !fingerprintMatches(cfg_.fp, sha);
  if (certBad_) {
    fail(io, Why::WrongCert);
    return;
  }
  helloSent_ = false;
  replyLen_ = 0;
  go(Phase::Hello, io.now());
}

// One write within its bound; a failed one ends the connection.
bool Link::send(LinkIo &io, const uint8_t *data, size_t n) {
  if (!io.write(data, n, WRITE_MS)) {
    fail(io, Why::WriteFailed);
    return false;
  }
  lastTx_ = io.now();
  return true;
}

void Link::sayHello(LinkIo &io) {
  char line[MAX_LINE + 2];
  size_t n = helloLine(line, MAX_LINE, version_, cfg_.token);
  line[n++] = '\n';
  if (!send(io, (const uint8_t *)line, n)) return;
  helloSent_ = true;
  replyLen_ = 0;
  tx_.clear();  // lines queued for an earlier link are stale
  helloAt_ = lastTx_;
}

static const char REFUSED[] = "REFUSED ";            // how a refusal begins
static const size_t REFUSED_LEN = sizeof REFUSED - 1;  // its length

void Link::replyStep(LinkIo &io) {
  uint32_t now = io.now();
  int n = io.read(reply_ + replyLen_, sizeof reply_ - replyLen_);
  if (n < 0) {
    fail(io, Why::Closed);
    return;
  }
  if (n == 0) {
    if (now - helloAt_ >= HELLO_REPLY_MS) fail(io, Why::Silent);
    return;
  }
  replyLen_ += (size_t)n;
  if (memcmp(reply_, REFUSED, replyLen_ < REFUSED_LEN ? replyLen_ : REFUSED_LEN) != 0) {
    // not a refusal: the station is speaking the protocol, the link is up
    rx_.push(reply_, replyLen_);
    replyLen_ = 0;
    failures_ = 0;
    upCount_++;
    why_ = Why::None;
    lastRx_ = now;
    go(Phase::Up, now);
    return;
  }
  if (replyLen_ < REFUSED_LEN) return;  // may still become one
  if (replyLen_ < sizeof reply_ && !memchr(reply_, '\n', replyLen_)) return;  // the rest of the line
  refused(io);
}

// reply_ begins with "REFUSED ": the word after it says how long to stay away.
void Link::refused(LinkIo &io) {
  char word[16] = "";
  for (size_t i = 0; i + 1 < sizeof word && REFUSED_LEN + i < replyLen_; i++) {
    char c = (char)reply_[REFUSED_LEN + i];
    if (c == '\r' || c == '\n') break;
    word[i] = c;
  }
  if (strcmp(word, "usb") == 0) retryLater(io, Why::RefusedUsb, REFUSED_LONG_MS);
  else if (strcmp(word, "token") == 0) retryLater(io, Why::RefusedToken, REFUSED_LONG_MS);
  else if (strcmp(word, "busy") == 0) retryLater(io, Why::RefusedBusy, REFUSED_BUSY_MS);
  else fail(io, Why::RefusedOther);  // "REFUSED hello" and the like: an ordinary failed connection
}

void Link::upStep(LinkIo &io) {
  uint32_t now = io.now();
  if (!io.wifiConnected()) {  // the network is gone: join again, then dial
    io.close();
    joined_ = false;
    waitMs_ = 0;  // the last wait is long over, and may be so old that the clock has wrapped since
    why_ = Why::Closed;
    join(now);
    return;
  }
  // in: up to 1,024 bytes a pass, and only while the loop's ring has room for a whole read
  uint8_t in[128];
  for (int reads = 0; reads < 8 && rx_.room() >= sizeof in; reads++) {
    int n = io.read(in, sizeof in);
    if (n < 0) {
      fail(io, Why::Closed);
      return;
    }
    if (n == 0) break;
    rx_.push(in, (size_t)n);
    lastRx_ = io.now();
  }
  // out: what is queued, else "K" when idle, which is all the station's keep-alive needs
  uint8_t out[256];
  size_t n = tx_.peek(out, sizeof out);
  if (n) {
    if (!send(io, out, n)) return;
    tx_.drop(n);
  } else if ((int32_t)(now - (lastTx_ + KEEPALIVE_MS)) >= 0) {
    static const uint8_t K[] = {'K', '\n'};  // the keep-alive line
    if (!send(io, K, sizeof K)) return;
  }
  if (io.now() - lastRx_ >= SILENCE_MS) fail(io, Why::Silent);
}

// ---- the OLED's words ----
// A row holds 21 characters; out was zeroed, so the rest of the row stays empty.
static void put(char (&row)[22], const char *text) {
  size_t n = strlen(text);
  memcpy(row, text, n < sizeof row - 1 ? n : sizeof row - 1);
}

// The stored network's name, at most 16 characters, with '?' for what the font has not.
static void putNetwork(char (&row)[22], const Settings &s) {
  char text[22] = "Net: ";
  size_t at = strlen(text);
  for (size_t i = 0; i < s.ssidLen && i < 16; i++) {
    uint8_t c = s.ssid[i];
    text[at++] = c >= 0x20 && c < 0x7f ? (char)c : '?';
  }
  put(row, text);
}

bool netScreen(const NetView &v, Screen &out) {
  if (!v.configured || v.phase == Phase::UsbWins) return false;
  memset(&out, 0, sizeof out);
  if (v.wrongCert) {
    put(out.rows[0], "Wrong certificate");
    put(out.rows[1], "Set up again by USB");
    return true;
  }
  put(out.rows[0], "No Weigh Station");  // "No Weigh Station service" over two rows: the title font is not 24 wide
  put(out.rows[1], "service");
  put(out.rows[2], v.wifiJoined ? "Wi-Fi: connected" : v.wifiStalled ? "Wi-Fi: no network" : "Wi-Fi: joining");
  const char *refusal = nullptr;  // what the station last said, if it said no
  if (v.wifiJoined && v.why == Why::RefusedToken) refusal = "Refused: wrong token";
  else if (v.wifiJoined && v.why == Why::RefusedUsb) refusal = "Refused: USB in use";
  else if (v.wifiJoined && v.why == Why::RefusedBusy) refusal = "Refused: busy";
  if (refusal) put(out.rows[3], refusal);
  else if (v.settings && v.settings->ssidLen) putNetwork(out.rows[3], *v.settings);
  if (v.wifiJoined && v.settings && v.settings->addr[0]) {
    char station[MAX_ADDR + 8];  // "<address>:<port>", cut to the row by put()
    snprintf(station, sizeof station, "%s:%u", v.settings->addr, (unsigned)v.settings->port);
    put(out.rows[4], station);
  }
  return true;
}

}  // namespace panel
