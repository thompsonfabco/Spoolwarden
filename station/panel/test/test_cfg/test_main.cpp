// The line reader and the Wi-Fi set-up lines (CFG WIFI, CFG LINK, CFG CLEAR), their replies, the HELLO line and the
// certificate pin.
#include "../fakes.h"

using namespace panel;

void setUp() {}
void tearDown() {}

// Feeds bytes and writes down what came out: "[line]" and "!" for a line that was too long.
static std::string read(LineReader &r, const std::string &bytes) {
  std::string out;
  for (char c : bytes) {
    LineReader::Event e = r.feed(c);
    if (e == LineReader::Line) out += std::string("[") + r.buf + "]";
    if (e == LineReader::TooLong) out += "!";
  }
  return out;
}

// A line cut short and passed on could store half a password; a line lost leaves the station waiting.
static void test_lines_up_to_256_characters() {
  LineReader r;
  TEST_ASSERT_EQUAL_STRING("[a][b][c]", read(r, "a\nb\r\nc\r").c_str());
  TEST_ASSERT_EQUAL_STRING("", read(r, "\n\r\n\r").c_str());
  for (size_t n : {255u, 256u, 257u, 258u, 1000u}) {
    std::string line = repeat('x', n);
    std::string want = n <= 256 ? "[" + line + "]" : "!";
    TEST_ASSERT_EQUAL_STRING_MESSAGE(want.c_str(), read(r, line + "\n").c_str(), at("length", n));
    TEST_ASSERT_EQUAL_STRING_MESSAGE("[next]", read(r, "next\n").c_str(), at("after length", n));
  }
  TEST_ASSERT_EQUAL_STRING("!", read(r, repeat('y', 300) + "\r\n").c_str());  // said once
  TEST_ASSERT_EQUAL_STRING("", read(r, "half").c_str());                      // nothing until the line ends
  TEST_ASSERT_EQUAL_STRING("[half a line]", read(r, " a line\n").c_str());
}

// A set-up line and the reason the panel must give ("" for OK).
struct CfgCase {
  std::string line;  // as received
  const char *err;   // reason word, "" when it is taken
};

// Checks each case from a set-up that is already complete: a refused line changes nothing of it.
static void check(const CfgCase *cases, size_t n) {
  const Settings before = fullSettings();
  for (size_t i = 0; i < n; i++) {
    const CfgCase &c = cases[i];
    Settings s = before;
    CfgResult r = cfgParse(c.line.c_str(), s);
    const char *name = at(c.line.c_str(), i);
    TEST_ASSERT_TRUE_MESSAGE(r.isCfg, name);
    TEST_ASSERT_EQUAL_MESSAGE(!*c.err, r.ok, name);
    if (*c.err) {
      TEST_ASSERT_EQUAL_STRING_MESSAGE(c.err, r.err, name);
      TEST_ASSERT_TRUE_MESSAGE(same(before, s), name);
    }
  }
}
#define CHECK(cases) check(cases, sizeof(cases) / sizeof(cases)[0])

static std::string hexes(size_t bytes) { return repeat('4', 2 * bytes); }  // that many bytes, as hex

// A limit off by one refuses a real network, or takes one the radio cannot join.
static void test_network_name_and_password_limits() {
  const std::string ok = hexes(8);
  const CfgCase cases[] = {
      {"CFG WIFI " + hexes(1) + " " + ok, ""},
      {"CFG WIFI " + hexes(32) + " " + ok, ""},
      {"CFG WIFI " + hexes(32) + " " + hexes(63), ""},  // the longest real line
      {"CFG WIFI " + hexes(33) + " " + ok, "ssid"},
      {"CFG WIFI " + hexes(1) + " " + hexes(7), "password"},
      {"CFG WIFI " + hexes(1) + " " + hexes(8), ""},
      {"CFG WIFI " + hexes(1) + " " + hexes(9), ""},
      {"CFG WIFI " + hexes(1) + " " + hexes(62), ""},
      {"CFG WIFI " + hexes(1) + " " + hexes(63), ""},
      {"CFG WIFI " + hexes(1) + " " + hexes(64), "password"},  // a raw 64-digit key is not taken
      {"CFG WIFI " + hexes(1) + " -", ""},
      {"CFG WIFI " + hexes(1) + " --", "hex"},
      {"CFG WIFI 4 " + ok, "hex"},
      {"CFG WIFI 444 " + ok, "hex"},
      {"CFG WIFI 4g " + ok, "hex"},
      {"CFG WIFI g4 " + ok, "hex"},
      {"CFG WIFI - " + ok, "hex"},
      {"CFG WIFI " + hexes(1) + " " + ok + "4", "hex"},
      {"CFG WIFI " + hexes(1) + " " + ok + "zz", "hex"},
      {"CFG WIFI", "ssid"},
      {"CFG WIFI " + hexes(1), "password"},
      {"CFG WIFI " + hexes(1) + " " + ok + " extra", "password"},
  };
  CHECK(cases);
}

// The same for the station's address, port, certificate and token.
static void test_station_limits() {
  const std::string fp = FP, token = TOKEN;
  auto link = [&](const std::string &a, const char *p, const std::string &f, const std::string &t) {
    return linkLine(a.c_str(), p, f.c_str(), t.c_str());
  };
  const CfgCase cases[] = {
      {link("a", "1", fp, token), ""},
      {link(repeat('a', 63), "80", fp, token), ""},
      {link(repeat('a', 64), "80", fp, token), ""},
      {link(repeat('a', 64), "65535", fp, token), ""},  // the longest real line
      {link(repeat('a', 65), "80", fp, token), "address"},
      {link("!~", "80", fp, token), ""},
      {link("a\tb", "80", fp, token), "address"},
      {link("a\x7f", "80", fp, token), "address"},
      {link("a\xc3\xa9", "80", fp, token), "address"},
      {link("h", "0", fp, token), "port"},
      {link("h", "65534", fp, token), ""},
      {link("h", "65535", fp, token), ""},
      {link("h", "65536", fp, token), "port"},
      {link("h", "99999", fp, token), "port"},
      {link("h", "000080", fp, token), "port"},  // six digits
      {link("h", "00080", fp, token), ""},
      {link("h", "-1", fp, token), "port"},
      {link("h", "+80", fp, token), "port"},
      {link("h", "80x", fp, token), "port"},
      {link("h", "80", fp.substr(1), token), "fingerprint"},
      {link("h", "80", fp + "0", token), "fingerprint"},
      {link("h", "80", fp.substr(1) + "g", token), "fingerprint"},
      {link("h", "80", fp, token.substr(1)), "token"},
      {link("h", "80", fp, token + "0"), "token"},
      {link("h", "80", fp, token.substr(1) + "g"), "token"},
      {"CFG LINK", "address"},
      {"CFG LINK h", "port"},
      {"CFG LINK h 80", "fingerprint"},
      {"CFG LINK h 80 " + fp, "token"},
      {link("h", "80", fp, token) + " extra", "token"},
  };
  CHECK(cases);
}

// The station shows the person the first reason: with two faults it must be the earlier one.
static void test_reasons_and_their_order() {
  const std::string fp = FP, token = TOKEN;
  const CfgCase cases[] = {
      {"CFG", "cfg"},
      {"CFG ", "cfg"},
      {"CFG WIPE", "cfg"},
      {"CFG wifi 44 -", "cfg"},
      {"CFG CLEAR now", "cfg"},
      {"CFG WIFI zz 12", "hex"},                  // name's hex before the password
      {"CFG WIFI " + hexes(33) + " zz", "ssid"},  // name's length before the password's hex
      {"CFG WIFI " + hexes(33), "ssid"},          // and before the missing password
      {"CFG WIFI " + hexes(1) + " zz extra", "hex"},
      {"CFG WIFI " + hexes(1) + " " + hexes(7) + " extra", "password"},
      {"CFG LINK a\x7f 0 x y", "address"},
      {"CFG LINK h 0 x y", "port"},
      {"CFG LINK h 80 x y", "fingerprint"},
      {"CFG LINK h 80 " + fp + " y z", "token"},
      {"CFG WIPE " + repeat('z', 248), "long"},  // 257 characters: "long" before anything else
  };
  CHECK(cases);
}

// The longest line is 256 characters; one more is refused even when its words are good.
static void test_set_up_line_length() {
  std::string line = "CFG CLEAR";
  line += repeat(' ', 256 - line.size());
  const CfgCase cases[] = {{line, ""}, {line + " ", "long"}};
  CHECK(cases);
}

// Lines that are not set-up lines go on to the command parser.
static void test_other_lines_are_not_set_up() {
  static const char *const LINES[] = {"", "?", "C", "CF", "CFGX", "CFG1 CLEAR", "cfg CLEAR", " CFG CLEAR", "L 1 1"};
  for (const char *line : LINES) {
    Settings s = fullSettings();
    CfgResult r = cfgParse(line, s);
    TEST_ASSERT_FALSE_MESSAGE(r.isCfg, line);
    TEST_ASSERT_FALSE_MESSAGE(r.ok, line);
    TEST_ASSERT_TRUE_MESSAGE(same(fullSettings(), s), line);
  }
}

// What is stored is what the station sent, byte for byte: a changed byte means the panel never joins.
static void test_values_are_taken_as_sent() {
  Settings s;
  TEST_ASSERT_FALSE(s.configured());
  TEST_ASSERT_TRUE(cfgParse("CFG WIFI 00fF207a 0A0b0c0d0e0f1011", s).ok);
  TEST_ASSERT_FALSE(s.configured());  // a network without a station
  TEST_ASSERT_EQUAL(4, s.ssidLen);
  TEST_ASSERT_EQUAL_MEMORY("\x00\xff\x20\x7a", s.ssid, 4);
  TEST_ASSERT_EQUAL(8, s.passLen);
  TEST_ASSERT_EQUAL_MEMORY("\x0a\x0b\x0c\x0d\x0e\x0f\x10\x11", s.pass, 8);
  std::string upper = FP, token = "00112233445566778899AABBCCDDEEFF";
  for (char &c : upper) c = (char)toupper(c);
  TEST_ASSERT_TRUE(cfgParse(linkLine("10.0.0.7", "65535", upper.c_str(), token.c_str()).c_str(), s).ok);
  TEST_ASSERT_TRUE(s.configured());
  TEST_ASSERT_EQUAL_STRING("10.0.0.7", s.addr);
  TEST_ASSERT_EQUAL_UINT16(65535, s.port);
  TEST_ASSERT_EQUAL_STRING(FP, s.fp);  // lower case from here on
  TEST_ASSERT_EQUAL_STRING(TOKEN, s.token);
  TEST_ASSERT_EQUAL(4, s.ssidLen);  // the network is still there
  TEST_ASSERT_TRUE(cfgParse("CFG WIFI 41 -", s).ok);
  TEST_ASSERT_EQUAL(1, s.ssidLen);
  TEST_ASSERT_EQUAL(0, s.passLen);  // the old password does not stay with an open network
  TEST_ASSERT_TRUE(s.configured());
  TEST_ASSERT_TRUE(cfgParse("CFG CLEAR", s).ok);
  TEST_ASSERT_TRUE(same(Settings(), s));

  Settings onlyLink = setUp_(nullptr, linkLine("h", "1", FP, TOKEN));
  TEST_ASSERT_FALSE(onlyLink.configured());
}

// The station reads these words; anything else reads as a panel that failed.
static void test_replies() {
  char out[24];
  TEST_ASSERT_EQUAL(2, cfgReply(true, "", out, sizeof out));
  TEST_ASSERT_EQUAL_STRING("OK", out);
  TEST_ASSERT_EQUAL(15, cfgReply(false, "fingerprint", out, sizeof out));
  TEST_ASSERT_EQUAL_STRING("ERR fingerprint", out);
  TEST_ASSERT_EQUAL(9, cfgReply(false, "store", out, sizeof out));
  TEST_ASSERT_EQUAL_STRING("ERR store", out);
  TEST_ASSERT_EQUAL(5, cfgReply(false, "fingerprint", out, 6));  // never past the buffer
  TEST_ASSERT_EQUAL_STRING("ERR f", out);
}

// The station reads the version from this line to decide whether to flash; the token goes only when asked for.
static void test_hello_line() {
  char out[80];
  size_t n = helloLine(out, sizeof out, "15", nullptr);
  TEST_ASSERT_EQUAL_STRING("HELLO intake-panel 15 esp32c3", out);
  TEST_ASSERT_EQUAL(strlen(out), n);
  n = helloLine(out, sizeof out, "15", TOKEN);
  TEST_ASSERT_EQUAL_STRING("HELLO intake-panel 15 esp32c3 00112233445566778899aabbccddeeff", out);
  TEST_ASSERT_EQUAL(strlen(out), n);
  n = helloLine(out, 10, "15", TOKEN);
  TEST_ASSERT_EQUAL(9, n);
  TEST_ASSERT_EQUAL_STRING("HELLO int", out);
}

// A pin that skips a byte lets another machine take the station's place and read the token.
static void test_certificate_pin() {
  uint8_t sha[32];
  for (int i = 0; i < 32; i++) sha[i] = (uint8_t)i;
  TEST_ASSERT_TRUE(fingerprintMatches(FP, sha));
  std::string upper = FP;
  for (char &c : upper) c = (char)toupper(c);
  TEST_ASSERT_TRUE(fingerprintMatches(upper.c_str(), sha));
  for (int i = 0; i < 32; i++) {
    for (uint8_t bit : {0x01, 0x10, 0x80}) {
      sha[i] ^= bit;
      TEST_ASSERT_FALSE_MESSAGE(fingerprintMatches(FP, sha), at("changed byte", i));
      sha[i] ^= bit;
    }
  }
  TEST_ASSERT_FALSE(fingerprintMatches("", sha));
  TEST_ASSERT_FALSE(fingerprintMatches(std::string(FP).substr(2).c_str(), sha));
  TEST_ASSERT_FALSE(fingerprintMatches((std::string(FP) + "00").c_str(), sha));
  TEST_ASSERT_FALSE(fingerprintMatches((std::string(FP).substr(1) + "g").c_str(), sha));
}

int main() {
  UNITY_BEGIN();
  RUN_TEST(test_lines_up_to_256_characters);
  RUN_TEST(test_network_name_and_password_limits);
  RUN_TEST(test_station_limits);
  RUN_TEST(test_reasons_and_their_order);
  RUN_TEST(test_set_up_line_length);
  RUN_TEST(test_other_lines_are_not_set_up);
  RUN_TEST(test_values_are_taken_as_sent);
  RUN_TEST(test_replies);
  RUN_TEST(test_hello_line);
  RUN_TEST(test_certificate_pin);
  return UNITY_END();
}
