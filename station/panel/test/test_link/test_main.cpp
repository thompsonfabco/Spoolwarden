// The Wi-Fi link to the station service as a state machine, driven by a fake network and clock: nothing before the
// certificate matched, every wait within its bound, the waits after failures and refusals, USB first, and the words
// on the screen meanwhile.
#include <memory>
#include "../fakes.h"

using namespace panel;

void setUp() {}
void tearDown() {}

static const std::string HELLO = std::string("HELLO intake-panel 15 esp32c3 ") + TOKEN + "\n";  // opens the link
static const char *const KEEP = "K\n";                                                         // when idle

// A link with its two rings and the network under it.
struct Rig {
  ByteRing<4096> rx;                // station to panel
  ByteRing<1024> tx;                // panel to station
  FakeNet net;                      // clock and network
  Link link{rx, tx, "15"};          // under test

  explicit Rig(uint32_t start = 1000) {
    net.t = start;
    link.configure(fullSettings());
  }
  void step() { link.step(net); }
  void stepAt(uint32_t t) { net.t = t; step(); }
  // Steps without letting time pass until the link is in that phase.
  void to(Phase p) {
    for (int i = 0; i < 20 && link.phase() != p; i++) step();
    TEST_ASSERT_EQUAL_MESSAGE((int)p, (int)link.phase(), "phase not reached");
  }
  void toHelloSent() {
    for (int i = 0; i < 20 && net.out.empty(); i++) step();
    TEST_ASSERT_EQUAL_STRING(HELLO.c_str(), net.out.c_str());
  }
  void toUp() {
    toHelloSent();
    net.in = "V 50\n";
    step();
    TEST_ASSERT_TRUE(link.up());
    received();
    net.out.clear();
  }
  // Everything the station's bytes left in the ring.
  std::string received() {
    uint8_t b[4096];
    size_t n = rx.pop(b, sizeof b);
    return std::string((char *)b, n);
  }
  void push(const std::string &s) { TEST_ASSERT_TRUE(tx.push((const uint8_t *)s.data(), s.size())); }
};

// After a failure at the present time, the next dial comes `wait` ms later and not one ms sooner.
static void expectWait(Rig &r, uint32_t wait) {
  const uint32_t from = r.net.t;
  const int dials = r.net.lookups;
  TEST_ASSERT_EQUAL((int)Phase::Waiting, (int)r.link.phase());
  r.stepAt(from + wait - 1);
  TEST_ASSERT_EQUAL_MESSAGE(dials, r.net.lookups, at("dialled before the wait ended", wait));
  r.stepAt(from + wait);
  TEST_ASSERT_EQUAL_MESSAGE(dials + 1, r.net.lookups, at("not dialled when the wait ended", wait));
}

// A panel set up for USB only must not power the radio.
static void test_radio_stays_off_without_a_full_set_up() {
  const Settings none, wifi = setUp_(WIFI_LINE, ""), station = setUp_(nullptr, linkLine("h", "1", FP, TOKEN));
  for (const Settings &s : {none, wifi, station}) {
    Rig r;
    r.link.configure(s);
    for (int i = 0; i < 5; i++) r.stepAt(r.net.t + 30000);
    TEST_ASSERT_EQUAL((int)Phase::Off, (int)r.link.phase());
    TEST_ASSERT_FALSE(r.link.configured());
    TEST_ASSERT_EQUAL(0, r.net.begins + r.net.stops + r.net.lookups + r.net.writes);
  }
}

// The normal day: join, dial, check, greet, carry lines.
static void test_comes_up_and_greets_the_station() {
  Rig r;
  r.toHelloSent();
  TEST_ASSERT_EQUAL((int)Phase::Hello, (int)r.link.phase());
  TEST_ASSERT_FALSE(r.link.up());
  TEST_ASSERT_EQUAL_STRING("station.lan", r.net.host.c_str());
  TEST_ASSERT_EQUAL_UINT16(8443, r.net.port);
  TEST_ASSERT_EQUAL(1, r.net.begins);
  r.net.in = "L 1 0\n";
  r.step();
  TEST_ASSERT_TRUE(r.link.up());
  TEST_ASSERT_EQUAL(1, r.link.upCount());
  TEST_ASSERT_TRUE(r.link.wifiJoined());
  TEST_ASSERT_EQUAL((int)Why::None, (int)r.link.why());
  TEST_ASSERT_EQUAL_STRING("L 1 0\n", r.received().c_str());  // the first bytes are not lost
  TEST_ASSERT_TRUE(r.net.connectBound > 0 && r.net.connectBound <= 2000);
  TEST_ASSERT_TRUE(r.net.tlsBound > 0 && r.net.tlsBound <= 3000);
  TEST_ASSERT_TRUE(r.net.writeBound > 0 && r.net.writeBound <= 1000);
}

// The token is the key to the station: not one byte may go to a machine whose certificate is not the pinned one.
static void test_nothing_is_sent_before_the_certificate_matched() {
  {
    Rig good;
    good.toHelloSent();
    TEST_ASSERT_TRUE_MESSAGE(good.net.checksAtFirstWrite > 0, "written before the certificate was looked at");
  }
  static const int WRONG_BYTE[] = {0, 15, 31, -1};  // -1: the certificate cannot be read
  for (int byte : WRONG_BYTE) {
    Rig r;
    if (byte < 0) r.net.shaOk = false;
    else r.net.sha[byte] ^= 1;
    r.to(Phase::Handshaking);
    const int closes = r.net.closes;
    r.to(Phase::Waiting);
    for (int i = 0; i < 3; i++) r.step();
    TEST_ASSERT_EQUAL_MESSAGE(0, r.net.writes, at("wrong byte", byte + 1));
    TEST_ASSERT_TRUE(r.net.closes > closes);
    TEST_ASSERT_TRUE(r.link.wrongCert());
    TEST_ASSERT_EQUAL((int)Why::WrongCert, (int)r.link.why());
    expectWait(r, 1000);
    r.net.shaOk = true;
    for (int i = 0; i < 32; i++) r.net.sha[i] = (uint8_t)i;
    r.toHelloSent();  // the right station again: the warning goes
    TEST_ASSERT_FALSE(r.link.wrongCert());
  }
}

// Joining that never works: the screen says so after 10 s, and the join is begun again every 20 s.
static void test_joining_the_network() {
  for (uint32_t start : STARTS) {
    Rig r(start);
    r.net.wifi = false;
    r.step();
    TEST_ASSERT_EQUAL((int)Phase::Joining, (int)r.link.phase());
    TEST_ASSERT_EQUAL(1, r.net.begins);
    r.stepAt(start + 9999);
    TEST_ASSERT_FALSE(r.link.wifiStalled());
    r.stepAt(start + 10000);
    TEST_ASSERT_TRUE(r.link.wifiStalled());
    TEST_ASSERT_FALSE(r.link.wifiJoined());
    r.stepAt(start + 19999);
    TEST_ASSERT_EQUAL(1, r.net.begins);
    r.stepAt(start + 20000);
    TEST_ASSERT_EQUAL(2, r.net.begins);
    r.stepAt(start + 39999);
    TEST_ASSERT_EQUAL(2, r.net.begins);
    r.stepAt(start + 40000);
    TEST_ASSERT_EQUAL(3, r.net.begins);
    TEST_ASSERT_EQUAL(0, r.net.lookups);
    r.net.wifi = true;
    r.step();
    TEST_ASSERT_TRUE(r.link.wifiJoined());
    TEST_ASSERT_FALSE(r.link.wifiStalled());
    r.toHelloSent();
  }
}

// A way one attempt can end.
struct Failure {
  const char *name;            // for the failure message
  void (*arrange)(FakeNet &);  // makes the network do it
  Why why;                     // what the link then reports
};

// A station or network that fails at any step: the link closes, says why, and tries again after 1 s.
static void test_every_step_that_can_fail() {
  static const Failure CASES[] = {
      {"lookup", [](FakeNet &n) { n.lookup = LookupState::Failed; }, Why::NoRoute},
      {"connect", [](FakeNet &n) { n.tcpOk = false; }, Why::NoConnect},
      {"handshake", [](FakeNet &n) { n.tlsOk = false; }, Why::NoHandshake},
      {"hello write", [](FakeNet &n) { n.writeOk = false; }, Why::WriteFailed},
      {"closed after hello", [](FakeNet &n) { n.stationClosed = true; }, Why::Closed},
  };
  for (const Failure &f : CASES) {
    Rig r;
    f.arrange(r.net);
    for (int i = 0; i < 20 && r.link.why() == Why::None; i++) r.step();
    TEST_ASSERT_EQUAL_MESSAGE((int)f.why, (int)r.link.why(), f.name);
    TEST_ASSERT_EQUAL_MESSAGE(1, r.link.failures(), f.name);
    TEST_ASSERT_TRUE_MESSAGE(r.net.closes > 0, f.name);
    TEST_ASSERT_FALSE_MESSAGE(r.link.wrongCert(), f.name);  // "set up again" is for a wrong certificate only
    expectWait(r, 1000);
    r.net = FakeNet();  // all well again: the next attempt sends the whole HELLO
    r.net.t = 60000;
    r.toHelloSent();
  }
}

// A station that is off must not be hammered, and must be found again within 15 s of coming back.
static void test_the_wait_doubles_up_to_15_s() {
  static const uint32_t WAITS[] = {1000, 2000, 4000, 8000, 15000, 15000, 15000};
  TEST_ASSERT_EQUAL_UINT32(0, backoffMs(0));
  for (int i = 0; i < 7; i++) TEST_ASSERT_EQUAL_UINT32(WAITS[i], backoffMs(i + 1));
  TEST_ASSERT_EQUAL_UINT32(15000, backoffMs(1000));
  TEST_ASSERT_EQUAL_UINT32(15000, backoffMs(0xFFFFFFFFu));
  for (uint32_t start : STARTS) {
    Rig r(start);
    r.net.tcpOk = false;
    r.to(Phase::Connecting);
    r.step();
    for (int i = 0; i < 7; i++) {
      expectWait(r, WAITS[i]);
      r.to(Phase::Connecting);
      r.step();
    }
    r.net.tcpOk = true;  // once it worked, the next failure waits 1 s again
    r.net.t += 15000;
    r.toUp();
    TEST_ASSERT_EQUAL(0, r.link.failures());
    r.net.stationClosed = true;
    r.step();
    expectWait(r, 1000);
  }
}

// A name that never resolves is given up after 2 s.
static void test_lookup_bound() {
  for (uint32_t start : STARTS) {
    Rig r(start);
    r.net.lookup = LookupState::Pending;
    r.to(Phase::Resolving);
    r.stepAt(start + 1999);
    TEST_ASSERT_EQUAL((int)Phase::Resolving, (int)r.link.phase());
    r.stepAt(start + 2000);
    TEST_ASSERT_EQUAL((int)Why::NoRoute, (int)r.link.why());
    expectWait(r, 1000);
  }
}

// A station that takes the HELLO and says nothing is given 5 s, counted from when the HELLO had gone out.
static void test_silence_after_the_hello() {
  for (uint32_t start : STARTS) {
    for (bool slow : {false, true}) {
      Rig r(start);
      r.net.slow = slow;
      r.toHelloSent();
      const uint32_t sent = r.net.t;
      r.stepAt(sent + 4999);
      TEST_ASSERT_EQUAL((int)Phase::Hello, (int)r.link.phase());
      r.stepAt(sent + 5000);
      TEST_ASSERT_EQUAL((int)Why::Silent, (int)r.link.why());
      expectWait(r, 1000);
    }
  }
}

// A refusal, what it means and how long the panel stays away.
struct Refusal {
  const char *line;  // from the station
  Why why;           // reported
  uint32_t wait;     // until the next dial
  uint32_t failed;   // failures counted
};

static const Refusal REFUSALS[] = {  // every reason, and the shapes a line can take
    {"REFUSED usb\n", Why::RefusedUsb, 30000, 0},
    {"REFUSED usb\r\n", Why::RefusedUsb, 30000, 0},
    {"REFUSED token\n", Why::RefusedToken, 30000, 0},
    {"REFUSED busy\n", Why::RefusedBusy, 2000, 0},
    {"REFUSED hello\n", Why::RefusedOther, 1000, 1},
    {"REFUSED tokens\n", Why::RefusedOther, 1000, 1},
    {"REFUSED \n", Why::RefusedOther, 1000, 1},
    {"REFUSED a very long reason that never ends and never ends\n", Why::RefusedOther, 1000, 1},
};

// TCP may hand a refusal over in any pieces: split at every place, and byte by byte, it must still be read as one and
// never reach the panel as a command.
static void test_refusals_in_pieces() {
  for (const Refusal &c : REFUSALS) {
    const std::string line = c.line;
    for (size_t split = 0; split <= line.size(); split++) {  // split == size(): byte by byte
      Rig r;
      r.toHelloSent();
      std::vector<std::string> pieces;
      if (split == line.size())
        for (char ch : line) pieces.push_back(std::string(1, ch));
      else if (split == 0) pieces.push_back(line);
      else pieces = {line.substr(0, split), line.substr(split)};
      for (const std::string &p : pieces) {
        if (r.link.phase() != Phase::Hello) break;
        r.net.in += p;
        r.step();
        r.step();
      }
      const char *name = at(c.line, split);
      TEST_ASSERT_EQUAL_MESSAGE((int)c.why, (int)r.link.why(), name);
      TEST_ASSERT_EQUAL_MESSAGE((int)Phase::Waiting, (int)r.link.phase(), name);
      TEST_ASSERT_EQUAL_MESSAGE(c.failed, r.link.failures(), name);
      TEST_ASSERT_EQUAL_MESSAGE(0, r.link.upCount(), name);
      TEST_ASSERT_EQUAL_MESSAGE(0, r.rx.used(), name);
    }
    Rig r;  // and its wait
    r.toHelloSent();
    r.net.in = line;
    for (int i = 0; i < 3 && r.link.phase() == Phase::Hello; i++) r.step();
    expectWait(r, c.wait);
  }
}

// A refusal shows the station is reachable, so the doubling starts over.
static void test_a_refusal_resets_the_doubling() {
  Rig r;
  r.net.tcpOk = false;
  r.to(Phase::Connecting);
  r.step();
  expectWait(r, 1000);
  r.to(Phase::Connecting);
  r.step();
  expectWait(r, 2000);
  r.net.tcpOk = true;
  r.toHelloSent();
  r.net.in = "REFUSED busy\n";
  r.step();
  expectWait(r, 2000);
  r.net.tcpOk = false;
  r.to(Phase::Connecting);
  r.step();
  expectWait(r, 1000);
}

// A half refusal followed by silence, or by the connection closing, ends the attempt.
static void test_a_refusal_that_stops_part_way() {
  Rig silent;
  silent.toHelloSent();
  silent.net.in = "REFUS";
  silent.step();
  silent.stepAt(silent.net.t + 5000);
  TEST_ASSERT_EQUAL((int)Why::Silent, (int)silent.link.why());
  TEST_ASSERT_EQUAL(0, silent.rx.used());

  Rig closed;
  closed.toHelloSent();
  closed.net.in = "REFUSED us";
  closed.step();
  closed.net.stationClosed = true;
  closed.step();
  TEST_ASSERT_EQUAL((int)Why::Closed, (int)closed.link.why());
  TEST_ASSERT_EQUAL(0, closed.rx.used());
}

// A first line that only begins like a refusal is the station speaking: every byte of it reaches the panel.
static void test_a_line_that_starts_like_a_refusal() {
  Rig r;
  r.toHelloSent();
  r.net.in = "REF";
  r.step();
  TEST_ASSERT_FALSE(r.link.up());
  r.net.in = "RESH\n";
  r.step();
  TEST_ASSERT_TRUE(r.link.up());
  TEST_ASSERT_EQUAL_STRING("REFRESH\n", r.received().c_str());
}

// The station drops a panel it has not heard from: "K" after 500 ms with nothing else to say.
static void test_keep_alive() {
  for (uint32_t start : STARTS) {
    Rig r(start);
    r.toUp();
    const uint32_t up = r.net.t;
    r.stepAt(up + 499);
    TEST_ASSERT_EQUAL_STRING("", r.net.out.c_str());
    r.stepAt(up + 500);
    TEST_ASSERT_EQUAL_STRING(KEEP, r.net.out.c_str());
    r.stepAt(up + 999);
    TEST_ASSERT_EQUAL_STRING(KEEP, r.net.out.c_str());
    r.stepAt(up + 1000);
    TEST_ASSERT_EQUAL_STRING("K\nK\n", r.net.out.c_str());
    r.net.out.clear();
    r.push("P H\n");
    r.stepAt(up + 1400);
    TEST_ASSERT_EQUAL_STRING("P H\n", r.net.out.c_str());
    r.stepAt(up + 1899);  // a line of its own counts: the K waits from it
    TEST_ASSERT_EQUAL_STRING("P H\n", r.net.out.c_str());
    r.stepAt(up + 1900);
    TEST_ASSERT_EQUAL_STRING("P H\nK\n", r.net.out.c_str());
    TEST_ASSERT_TRUE(r.net.writeBound <= 1000);
  }
}

// A station that falls silent is noticed after 5 s, and any byte from it starts the 5 s again.
static void test_a_silent_station() {
  for (uint32_t start : STARTS) {
    Rig r(start);
    r.toUp();
    uint32_t heard = r.net.t;
    for (int i = 0; i < 3; i++) {
      r.stepAt(heard + 4999);
      TEST_ASSERT_TRUE(r.link.up());
      r.net.in = "x";
      r.step();
      heard = r.net.t;
    }
    r.stepAt(heard + 4999);
    TEST_ASSERT_TRUE(r.link.up());
    r.stepAt(heard + 5000);
    TEST_ASSERT_FALSE(r.link.up());
    TEST_ASSERT_EQUAL((int)Why::Silent, (int)r.link.why());
    expectWait(r, 1000);
  }
}

// The connection or the network ending while up.
static void test_losing_an_established_link() {
  static const Failure CASES[] = {
      {"station closed", [](FakeNet &n) { n.stationClosed = true; }, Why::Closed},
      {"line write", [](FakeNet &n) { n.writeOk = false; }, Why::WriteFailed},
      {"keep-alive write", [](FakeNet &n) { n.writeOk = false; n.t += 500; }, Why::WriteFailed},
  };
  for (const Failure &f : CASES) {
    Rig r;
    r.toUp();
    if (strcmp(f.name, "line write") == 0) r.push("P D\n");
    const int closes = r.net.closes;
    f.arrange(r.net);
    r.step();
    TEST_ASSERT_EQUAL_MESSAGE((int)f.why, (int)r.link.why(), f.name);
    TEST_ASSERT_TRUE_MESSAGE(r.net.closes > closes, f.name);
    expectWait(r, 1000);
  }
  Rig r;  // the network goes: join again, then dial at once
  r.toUp();
  r.net.wifi = false;
  r.step();
  TEST_ASSERT_EQUAL((int)Phase::Joining, (int)r.link.phase());
  TEST_ASSERT_FALSE(r.link.wifiJoined());
  r.net.wifi = true;
  r.net.out.clear();
  r.toHelloSent();
  r.net.in = "V 2\n";
  r.step();
  TEST_ASSERT_EQUAL(2, r.link.upCount());  // the loop tells the station about the NFC reader on each new link

  Rig w;  // and while waiting between attempts
  w.net.tcpOk = false;
  w.to(Phase::Connecting);
  w.step();
  w.net.wifi = false;
  w.step();
  TEST_ASSERT_EQUAL((int)Phase::Joining, (int)w.link.phase());
  TEST_ASSERT_FALSE(w.link.wifiJoined());
}

// A link that stayed up for weeks: the last wait between two dials is more than 2^31 ms old and must not hold the next
// dial back. With the network back, the panel dials with no time passing.
static void test_redial_at_once_after_25_days_up() {
  static const uint32_t DAY = 86400000u;  // ms
  for (uint32_t start : STARTS) {
    Rig r(start);
    r.toUp();
    r.net.t = start + 25 * DAY;
    r.net.in = "V 1\n";  // the station is still there
    r.step();
    TEST_ASSERT_TRUE(r.link.up());
    r.net.wifi = false;
    r.step();
    TEST_ASSERT_EQUAL((int)Phase::Joining, (int)r.link.phase());
    r.net.wifi = true;
    const int dials = r.net.lookups;
    r.step();  // joined
    r.step();  // dials
    TEST_ASSERT_EQUAL_MESSAGE(dials + 1, r.net.lookups, at("not dialled at once", start));
  }
}

// The same when a dial failed before the link came up, and the clock has since gone all the way round: the old wait
// must not be taken for a running one.
static void test_redial_at_once_when_the_clock_came_round() {
  for (uint32_t start : STARTS) {
    Rig r(start);
    r.net.tcpOk = false;
    r.to(Phase::Connecting);
    r.step();
    const uint32_t failed = r.net.t;  // a 1 s wait begins
    r.net.tcpOk = true;
    r.net.t = failed + 1000;
    r.toUp();
    r.net.t = failed + 200;  // 49.7 days later
    r.net.in = "V 1\n";
    r.step();
    TEST_ASSERT_TRUE(r.link.up());
    r.net.wifi = false;
    r.step();
    r.net.wifi = true;
    const int dials = r.net.lookups;
    r.step();
    r.step();
    TEST_ASSERT_EQUAL_MESSAGE(dials + 1, r.net.lookups, at("not dialled at once", start));
  }
}

// Brings a rig to each phase the link can be in when something else happens.
static const Phase PHASES[] = {Phase::Joining,     Phase::Waiting, Phase::Resolving, Phase::Connecting,
                               Phase::Handshaking, Phase::Hello,   Phase::Up};

static void bring(Rig &r, Phase p) {
  if (p == Phase::Joining) r.net.wifi = false;
  if (p == Phase::Up) r.toUp();
  else if (p == Phase::Hello) r.toHelloSent();
  else r.to(p);
}

// The cable is plugged in at any moment: the Wi-Fi link closes and stays closed, and comes back when USB goes quiet.
static void test_usb_takes_over_in_every_state() {
  for (Phase p : PHASES) {
    Rig r;
    bring(r, p);
    const int closes = r.net.closes;
    r.link.setUsbActive(true);
    r.step();
    const char *name = at("phase", (int)p);
    TEST_ASSERT_EQUAL_MESSAGE((int)Phase::UsbWins, (int)r.link.phase(), name);
    TEST_ASSERT_TRUE_MESSAGE(r.net.closes > closes, name);
    TEST_ASSERT_FALSE_MESSAGE(r.link.up(), name);
    const int calls = r.net.lookups + r.net.connects + r.net.handshakes + r.net.writes;
    for (int i = 0; i < 4; i++) r.stepAt(r.net.t + 20000);
    TEST_ASSERT_EQUAL_MESSAGE(calls, r.net.lookups + r.net.connects + r.net.handshakes + r.net.writes, name);
    r.link.setUsbActive(false);
    r.net.wifi = true;
    r.net.out.clear();
    r.net.in.clear();
    r.toHelloSent();
    TEST_ASSERT_EQUAL_MESSAGE(0, r.link.failures(), name);
  }
}

// A panel powered up with the station already on the cable never goes to the network.
static void test_usb_from_the_start_never_dials() {
  Rig r;
  r.link.setUsbActive(true);
  for (int i = 0; i < 5; i++) r.stepAt(r.net.t + 30000);
  TEST_ASSERT_EQUAL((int)Phase::UsbWins, (int)r.link.phase());
  TEST_ASSERT_EQUAL(0, r.net.begins + r.net.lookups + r.net.writes);
}

// USB ending after a long failure run starts afresh: no 15 s wait before the first dial.
static void test_after_usb_the_dial_is_immediate() {
  Rig r;
  r.net.tcpOk = false;
  for (int i = 0; i < 6; i++) {
    r.net.t += 15000;
    r.to(Phase::Connecting);
    r.step();
  }
  r.link.setUsbActive(true);
  r.step();
  r.link.setUsbActive(false);
  r.net.tcpOk = true;
  r.toHelloSent();
}

// The station closes, or the clock runs on with nothing happening: no state may hang.
static void test_a_station_that_closes_or_stays_silent_never_hangs_the_link() {
  for (Phase p : PHASES) {
    for (bool closes : {false, true}) {
      Rig r;
      if (p == Phase::Resolving) r.net.lookup = LookupState::Pending;
      bring(r, p);
      r.net.stationClosed = closes;
      if (p == Phase::Connecting) r.net.tcpOk = false;
      if (p == Phase::Handshaking) r.net.tlsOk = false;
      if (p == Phase::Joining) {  // the only state that may last: it keeps trying and says "no network"
        r.stepAt(r.net.t + 20000);
        TEST_ASSERT_EQUAL(2, r.net.begins);
        TEST_ASSERT_TRUE(r.link.wifiStalled());
        continue;
      }
      if (p == Phase::Waiting) {
        r.step();
        TEST_ASSERT_EQUAL((int)Phase::Resolving, (int)r.link.phase());
        continue;
      }
      for (int i = 0; i < 10 && r.link.why() == Why::None; i++) r.stepAt(r.net.t + 5000);
      TEST_ASSERT_TRUE_MESSAGE(r.link.why() != Why::None, at("stuck in phase", (int)p));
    }
  }
}

// New set-up lines while linked drop the old station at once; a clear turns the radio off.
static void test_new_settings_and_clear() {
  for (Phase p : PHASES) {
    Rig r;
    bring(r, p);
    const int stops = r.net.stops, closes = r.net.closes, begins = r.net.begins;
    r.link.configure(setUp_(WIFI_LINE, linkLine("new.lan", "9000", FP, TOKEN)));
    r.net.wifi = true;
    r.net.out.clear();
    r.step();
    TEST_ASSERT_TRUE_MESSAGE(r.net.stops > stops && r.net.closes > closes, at("phase", (int)p));
    TEST_ASSERT_FALSE(r.link.up());
    r.toHelloSent();
    TEST_ASSERT_EQUAL(begins + 1, r.net.begins);
    TEST_ASSERT_EQUAL_STRING("new.lan", r.net.host.c_str());
    TEST_ASSERT_EQUAL_UINT16(9000, r.net.port);
    TEST_ASSERT_EQUAL_STRING("new.lan", r.link.settings().addr);

    r.link.configure(Settings());
    const int stops2 = r.net.stops;
    r.step();
    TEST_ASSERT_EQUAL((int)Phase::Off, (int)r.link.phase());
    TEST_ASSERT_EQUAL(stops2 + 1, r.net.stops);
    TEST_ASSERT_FALSE(r.link.wrongCert());
    TEST_ASSERT_EQUAL((int)Why::None, (int)r.link.why());
  }
}

// New settings wipe what the old station did: no warning and no long wait carry over.
static void test_new_settings_forget_the_old_failure() {
  Rig r;
  r.net.sha[0] ^= 1;
  r.to(Phase::Handshaking);
  r.step();
  r.net.sha[0] ^= 1;
  r.link.configure(fullSettings());
  r.step();
  TEST_ASSERT_FALSE(r.link.wrongCert());
  TEST_ASSERT_EQUAL(0, r.link.failures());
  r.toHelloSent();
}

// Lines queued for a link that is gone must not reach the next one: an old button press would act again.
static void test_stale_lines_are_dropped_at_the_hello() {
  Rig r;
  r.push("P H\n");
  r.toHelloSent();
  r.net.in = "V 1\n";
  r.step();
  r.step();
  TEST_ASSERT_EQUAL(std::string::npos, r.net.out.find("P H"));
  TEST_ASSERT_EQUAL(0, r.tx.used());
}

// Long output goes out whole and in order.
static void test_the_send_ring_drains_in_order() {
  Rig r;
  r.toUp();
  std::string all;
  for (int i = 0; all.size() < 1000; i++) all += "TAG " + std::to_string(i) + "\n";
  all.resize(1023);  // the ring full
  r.push(all);
  TEST_ASSERT_FALSE(r.tx.push((const uint8_t *)"x", 1));
  for (int i = 0; i < 20 && r.tx.used(); i++) r.step();
  TEST_ASSERT_EQUAL_STRING(all.c_str(), r.net.out.c_str());
}

// Speech arrives faster than the loop takes it: a full ring holds the station back, nothing is lost.
static void test_a_full_receive_ring_loses_nothing() {
  Rig r;
  r.toUp();
  std::string sent;
  for (int i = 0; i < 20000; i++) sent += (char)(i * 31 + i / 251);
  r.net.in = sent;
  for (int i = 0; i < 40; i++) r.step();  // nobody empties the ring
  TEST_ASSERT_TRUE(r.rx.used() > 3800);
  std::string got;
  for (int i = 0; i < 100 && got.size() < sent.size(); i++) {
    got += r.received();
    r.step();
  }
  TEST_ASSERT_EQUAL(sent.size(), got.size());
  TEST_ASSERT_TRUE(sent == got);
}

// One step reads a bounded amount, so keep-alives and USB are still looked at while the station pours bytes in.
static void test_one_step_reads_a_bounded_amount() {
  Rig r;
  r.toUp();
  r.net.in = repeat('x', 3000);
  r.step();
  TEST_ASSERT_TRUE(r.rx.used() > 0 && r.rx.used() <= 1024);
}

// ---- the screen while there is no station ----

// What the screen is drawn from and what its rows must read.
struct ScreenCase {
  Phase phase;            // of the link
  Why why;                // last failure
  bool joined;            // on the network
  bool stalled;           // joining for too long
  bool wrongCert;         // the pin did not match
  const char *rows[5];    // title and body; nullptr title: the USB texts are shown instead
};

// The person reads these to find out what to fix.
static void test_screen_texts() {
  const Settings s = fullSettings();  // "Home", station.lan:8443
  static const ScreenCase CASES[] = {
      {Phase::Joining, Why::None, false, false, false, {"No Weigh Station", "service", "Wi-Fi: joining", "Net: Home", ""}},
      {Phase::Joining, Why::None, false, true, false, {"No Weigh Station", "service", "Wi-Fi: no network", "Net: Home", ""}},
      {Phase::Joining, Why::RefusedToken, false, false, false, {"No Weigh Station", "service", "Wi-Fi: joining", "Net: Home", ""}},
      {Phase::Waiting, Why::NoConnect, true, false, false, {"No Weigh Station", "service", "Wi-Fi: connected", "Net: Home", "station.lan:8443"}},
      {Phase::Waiting, Why::RefusedToken, true, false, false, {"No Weigh Station", "service", "Wi-Fi: connected", "Refused: wrong token", "station.lan:8443"}},
      {Phase::Waiting, Why::RefusedUsb, true, false, false, {"No Weigh Station", "service", "Wi-Fi: connected", "Refused: USB in use", "station.lan:8443"}},
      {Phase::Waiting, Why::RefusedBusy, true, false, false, {"No Weigh Station", "service", "Wi-Fi: connected", "Refused: busy", "station.lan:8443"}},
      {Phase::Waiting, Why::WrongCert, true, false, true, {"Wrong certificate", "Set up again by USB", "", "", ""}},
      {Phase::UsbWins, Why::WrongCert, true, false, true, {nullptr, "", "", "", ""}},
  };
  int i = 0;
  for (const ScreenCase &c : CASES) {
    NetView v;
    v.configured = true;
    v.phase = c.phase;
    v.why = c.why;
    v.wifiJoined = c.joined;
    v.wifiStalled = c.stalled;
    v.wrongCert = c.wrongCert;
    v.settings = &s;
    Screen out;
    memset(&out, '#', sizeof out);
    TEST_ASSERT_EQUAL_MESSAGE(c.rows[0] != nullptr, netScreen(v, out), at("case", i));
    if (c.rows[0])
      for (int row = 0; row < 5; row++) TEST_ASSERT_EQUAL_STRING_MESSAGE(c.rows[row], out.rows[row], at("case", i * 10 + row));
    i++;
  }
  NetView off;  // not set up for Wi-Fi: the USB texts
  Screen out;
  TEST_ASSERT_FALSE(netScreen(off, out));
}

// A network name may hold any bytes and an address may be long: the rows stay 21 characters of printable text.
static void test_screen_rows_fit() {
  Settings s = setUp_("CFG WIFI 411f207e7fff4242424242424242424242424242 -",
                      linkLine(repeat('h', 64).c_str(), "65535", FP, TOKEN));
  NetView v;
  v.configured = true;
  v.phase = Phase::Waiting;
  v.wifiJoined = true;
  v.settings = &s;
  Screen out;
  TEST_ASSERT_TRUE(netScreen(v, out));
  TEST_ASSERT_EQUAL_STRING("Net: A? ~??BBBBBBBBBB", out.rows[3]);
  TEST_ASSERT_EQUAL_STRING(repeat('h', 21).c_str(), out.rows[4]);
}

int main() {
  UNITY_BEGIN();
  RUN_TEST(test_radio_stays_off_without_a_full_set_up);
  RUN_TEST(test_comes_up_and_greets_the_station);
  RUN_TEST(test_nothing_is_sent_before_the_certificate_matched);
  RUN_TEST(test_joining_the_network);
  RUN_TEST(test_every_step_that_can_fail);
  RUN_TEST(test_the_wait_doubles_up_to_15_s);
  RUN_TEST(test_lookup_bound);
  RUN_TEST(test_silence_after_the_hello);
  RUN_TEST(test_refusals_in_pieces);
  RUN_TEST(test_a_refusal_resets_the_doubling);
  RUN_TEST(test_a_refusal_that_stops_part_way);
  RUN_TEST(test_a_line_that_starts_like_a_refusal);
  RUN_TEST(test_keep_alive);
  RUN_TEST(test_a_silent_station);
  RUN_TEST(test_losing_an_established_link);
  RUN_TEST(test_redial_at_once_after_25_days_up);
  RUN_TEST(test_redial_at_once_when_the_clock_came_round);
  RUN_TEST(test_usb_takes_over_in_every_state);
  RUN_TEST(test_usb_from_the_start_never_dials);
  RUN_TEST(test_after_usb_the_dial_is_immediate);
  RUN_TEST(test_a_station_that_closes_or_stays_silent_never_hangs_the_link);
  RUN_TEST(test_new_settings_and_clear);
  RUN_TEST(test_new_settings_forget_the_old_failure);
  RUN_TEST(test_stale_lines_are_dropped_at_the_hello);
  RUN_TEST(test_the_send_ring_drains_in_order);
  RUN_TEST(test_a_full_receive_ring_loses_nothing);
  RUN_TEST(test_one_step_reads_a_bounded_amount);
  RUN_TEST(test_screen_texts);
  RUN_TEST(test_screen_rows_fit);
  return UNITY_END();
}
