// Command lines, lamp and button timing, the byte rings and the speech samples (lib/panel_core).
#include "../fakes.h"
#include "panel_core.h"

using namespace panel;

void setUp() {}
void tearDown() {}

// One line from the station and what the panel must make of it.
struct LineCase {
  const char *line;  // as received
  bool ok;           // taken or ignored
  int a, b, c;       // its numbers when taken
};

// A limit off by one lets the station drive a lamp, beeper or speaker outside its range, or drops a valid command.
static void test_command_numbers_and_their_limits() {
  static const LineCase CASES[] = {
      {"?", true, 0, 0, 0},
      {"L 0 0", true, 0, 0, 0},         {"L 4 4", true, 4, 4, 0},        {"L 1 2", true, 1, 2, 0},
      {"L -1 0", false, 0, 0, 0},       {"L 5 0", false, 0, 0, 0},       {"L 0 -1", false, 0, 0, 0},
      {"L 0 5", false, 0, 0, 0},        {"L 1", false, 0, 0, 0},         {"L", false, 0, 0, 0},
      {"L x 1", false, 0, 0, 0},        {"B 100 1", true, 100, 1, 1},    {"B 10000 2000", true, 10000, 2000, 1},
      {"B 99 50", false, 0, 0, 0},      {"B 10001 50", false, 0, 0, 0},  {"B 440 0", false, 0, 0, 0},
      {"B 440 2001", false, 0, 0, 0},   {"B 440", false, 0, 0, 0},       {"B", false, 0, 0, 0},
      {"B 440 50 -3", true, 440, 50, 1}, {"B 440 50 0", true, 440, 50, 1}, {"B 440 50 1", true, 440, 50, 1},
      {"B 440 50 2", true, 440, 50, 2}, {"B 440 50 4", true, 440, 50, 4}, {"B 440 50 5", true, 440, 50, 5},
      {"B 440 50 6", true, 440, 50, 5}, {"A 1", true, 1, 0, 0},          {"A 1024", true, 1024, 0, 0},
      {"A 0", false, 0, 0, 0},          {"A 1025", false, 0, 0, 0},      {"A -1", false, 0, 0, 0},
      {"A", false, 0, 0, 0},            {"V 0", true, 0, 0, 0},          {"V 100", true, 100, 0, 0},
      {"V -1", false, 0, 0, 0},         {"V 101", false, 0, 0, 0},       {"V", false, 0, 0, 0},
      {"", false, 0, 0, 0},             {"X 1", false, 0, 0, 0},         {"l 1 1", false, 0, 0, 0},
  };
  for (const LineCase &c : CASES) {
    Command cmd;
    TEST_ASSERT_EQUAL_MESSAGE(c.ok, parseLine(c.line, cmd), c.line);
    if (!c.ok) continue;
    TEST_ASSERT_EQUAL_MESSAGE(c.line[0], cmd.kind, c.line);
    TEST_ASSERT_EQUAL_INT_MESSAGE(c.a, cmd.a, c.line);
    TEST_ASSERT_EQUAL_INT_MESSAGE(c.b, cmd.b, c.line);
    TEST_ASSERT_EQUAL_INT_MESSAGE(c.c, cmd.c, c.line);
    TEST_ASSERT_NULL_MESSAGE(cmd.text, c.line);
  }
}

// A display line and what it puts on which row.
struct RowCase {
  const char *line;  // as received
  int row;           // -1: ignored
  const char *text;  // what the row shows afterwards
};

// A wrong row or cut text shows the person the wrong spool data; a bad row number would write outside the screen.
static void test_display_rows() {
  static const RowCase CASES[] = {
      {"D 0 Ready", 0, "Ready"},     {"D 4 last row", 4, "last row"}, {"D 2  two spaces", 2, " two spaces"},
      {"D 3 a b  c ", 3, "a b  c "}, {"D 1", 1, ""},                  {"D 1 ", 1, ""},
      {"D 5 x", -1, ""},             {"D -1 x", -1, ""},              {"D 10 x", -1, ""},
      {"D", -1, ""},                 {"D ", -1, ""},                  {"D1 x", -1, ""},
      {"D 1x", -1, ""},              {"D a x", -1, ""},
  };
  for (const RowCase &c : CASES) {
    char line[32];
    memset(line, '#', sizeof line);  // anything read past the line's end shows up
    strcpy(line, c.line);
    Command cmd;
    TEST_ASSERT_EQUAL_MESSAGE(c.row >= 0, parseLine(line, cmd), c.line);
    if (c.row < 0) continue;
    TEST_ASSERT_EQUAL_INT_MESSAGE(c.row, cmd.a, c.line);
    TEST_ASSERT_EQUAL_STRING_MESSAGE(c.text, cmd.text, c.line);
  }
}

// A lamp mode, a time since it was set, and whether the lamp is lit then.
struct LampCase {
  uint8_t mode;  // as in "L"
  uint32_t ms;   // since the mode was set
  bool lit;      // expected
};

// The lamps tell the person which button to press: a wrong pattern says something else.
static void test_lamp_patterns() {
  static const LampCase CASES[] = {
      {0, 0, false},    {0, 1000, false},  {1, 0, true},     {1, 0xFFFFFFFFu, true},
      {2, 0, true},     {2, 249, true},    {2, 250, false},  {2, 499, false},  {2, 500, true},  {2, 100000, true},
      {3, 0, true},     {3, 89, true},     {3, 90, false},   {3, 179, false},  {3, 180, true},  {3, 269, true},
      {3, 270, false},  {3, 359, false},   {3, 360, true},   {3, 449, true},   {3, 450, false}, {3, 539, false},
      {3, 540, false},  {3, 720, false},   {3, 100080, false},
      {4, 0, true},     {4, 59, true},     {4, 60, false},   {4, 119, false},  {4, 120, true},
      {5, 0, false},    {255, 0, false},
  };
  for (const LampCase &c : CASES) TEST_ASSERT_EQUAL_MESSAGE(c.lit, lampLit(c.mode, c.ms), at("lamp mode/ms", c.mode * 100000000ul + c.ms));
}

// Holds the button in one state from `from` to `to` (inclusive), polled every ms, and returns what it said.
static std::string hold(ButtonTimer &b, bool pressed, uint32_t from, uint32_t length) {
  std::string said;
  for (uint32_t i = 0; i <= length; i++) {
    char c = b.poll(pressed, from + i);
    if (c) said += c;
  }
  return said;
}

// How long the button is held down and what it must say while held and on release.
struct PressCase {
  uint32_t held;        // ms between the debounced press and the release being seen
  const char *during;   // said while held
  const char *release;  // said on release
};

// A press lost or doubled stores or discards the wrong spool. Checked across the clock's wrap too.
static void test_button_short_and_long_press() {
  static const PressCase CASES[] = {
      {0, "", "P"}, {400, "", "P"}, {799, "", "P"}, {800, "L", ""}, {801, "L", ""}, {5000, "L", ""},
  };
  static const uint32_t FROM[] = {1000, 0xFFFFFFF0u, 0xFFFFFE00u, 0xFFFFFFC0u};
  for (uint32_t start : FROM) {
    for (const PressCase &c : CASES) {
      ButtonTimer b;
      hold(b, false, start - 100, 100);
      // the raw state changes at `start`; it counts DEBOUNCE_MS after the old state was last seen
      uint32_t down = start + ButtonTimer::DEBOUNCE_MS;
      TEST_ASSERT_EQUAL_STRING("", hold(b, true, start + 1, down - start - 1).c_str());
      std::string during = c.held ? hold(b, true, down + 1, c.held - 1) : "";
      // the release is seen `held` ms after the press counted (the long press fires on a poll at 800)
      if (c.held >= ButtonTimer::LONG_MS) during += hold(b, true, down + c.held, 0);
      TEST_ASSERT_EQUAL_STRING_MESSAGE(c.during, during.c_str(), at("held", c.held));
      std::string release = hold(b, false, down + c.held + ButtonTimer::DEBOUNCE_MS, 200);
      TEST_ASSERT_EQUAL_STRING_MESSAGE(c.release, release.c_str(), at("released", c.held));
    }
  }
}

// Contact bounce must not count as a press, nor end one: 29 ms is bounce, 30 ms is a change.
static void test_button_debounce() {
  static const uint32_t FROM[] = {1000, 0xFFFFFFF0u};
  for (uint32_t start : FROM) {
    for (uint32_t ms : {29u, 30u, 31u}) {
      ButtonTimer b;
      b.poll(false, start);
      std::string said;
      char c = b.poll(true, start + ms);
      if (c) said += c;
      TEST_ASSERT_EQUAL_MESSAGE(ms >= 30, b.down, at("press after ms", ms));
    }
    ButtonTimer b;  // chatter: never steady for long enough
    b.poll(false, start);
    for (uint32_t i = 1; i < 500; i++) TEST_ASSERT_EQUAL(0, b.poll(i % 20 < 10, start + i));
    TEST_ASSERT_FALSE(b.down);

    ButtonTimer held;  // a short drop-out while held does not release it, and the long press still comes once
    hold(held, false, start, 10);
    std::string said = hold(held, true, start + 11, 300);
    said += hold(held, false, start + 312, 10);
    said += hold(held, true, start + 323, 900);
    TEST_ASSERT_EQUAL_STRING("L", said.c_str());
    TEST_ASSERT_EQUAL_STRING("", hold(held, false, start + 1224, 100).c_str());
    said = hold(held, true, start + 1325, 100);  // the next press starts afresh
    said += hold(held, false, start + 1426, 100);
    TEST_ASSERT_EQUAL_STRING("P", said.c_str());
  }
}

// A ring that loses, repeats or half-takes bytes garbles lines between the station and the panel.
static void test_ring_full_and_wrapping() {
  ByteRing<8> r;
  uint8_t buf[16];
  TEST_ASSERT_EQUAL(0, r.used());
  TEST_ASSERT_EQUAL(7, r.room());
  TEST_ASSERT_EQUAL(0, r.pop(buf, sizeof buf));
  TEST_ASSERT_FALSE(r.push((const uint8_t *)"12345678", 8));  // one over: nothing of it is taken
  TEST_ASSERT_EQUAL(0, r.used());
  TEST_ASSERT_TRUE(r.push((const uint8_t *)"1234567", 7));  // exactly full
  TEST_ASSERT_EQUAL(0, r.room());
  TEST_ASSERT_FALSE(r.push((const uint8_t *)"x", 1));
  TEST_ASSERT_EQUAL(7, r.used());
  TEST_ASSERT_EQUAL(3, r.peek(buf, 3));  // a look does not remove
  TEST_ASSERT_EQUAL(7, r.used());
  r.drop(2);
  TEST_ASSERT_EQUAL(5, r.used());
  TEST_ASSERT_TRUE(r.push((const uint8_t *)"89", 2));  // round the end
  TEST_ASSERT_EQUAL(7, r.used());
  TEST_ASSERT_EQUAL(7, r.pop(buf, sizeof buf));
  TEST_ASSERT_EQUAL_MEMORY("3456789", buf, 7);
  uint8_t next = 0, expect = 0;
  for (int round = 0; round < 100; round++) {  // every position of head and tail
    for (int i = 0; i < 5; i++, next++) TEST_ASSERT_TRUE(r.push(&next, 1));
    TEST_ASSERT_EQUAL(5, r.pop(buf, sizeof buf));
    for (int i = 0; i < 5; i++) TEST_ASSERT_EQUAL_UINT8(expect++, buf[i]);
  }
  r.push((const uint8_t *)"abc", 3);
  r.clear();
  TEST_ASSERT_EQUAL(0, r.used());
  TEST_ASSERT_EQUAL(7, r.room());
  TEST_ASSERT_TRUE(r.push((const uint8_t *)"1234567", 7));
}

// Speech that clips, flips sign or ignores the volume is noise to the person.
static void test_speech_samples() {
  TEST_ASSERT_EQUAL_INT16(0, toPcm(128, 100));
  TEST_ASSERT_EQUAL_INT16(-32768, toPcm(0, 100));
  TEST_ASSERT_EQUAL_INT16(32512, toPcm(255, 100));
  TEST_ASSERT_EQUAL_INT16(-16384, toPcm(0, 50));
  TEST_ASSERT_EQUAL_INT16(0, toPcm(255, 0));
  TEST_ASSERT_EQUAL_INT16(325, toPcm(255, 1));
}

// A sample held for ever, or dropped at once, is a hum or a click from the speaker.
static void test_speech_fades_out() {
  TEST_ASSERT_EQUAL_INT16(20000, fadeTowardSilence(20000, 0));
  TEST_ASSERT_EQUAL_INT16(10000, fadeTowardSilence(20000, 200));
  TEST_ASSERT_EQUAL_INT16(50, fadeTowardSilence(20000, 399));
  TEST_ASSERT_EQUAL_INT16(0, fadeTowardSilence(20000, 400));
  TEST_ASSERT_EQUAL_INT16(0, fadeTowardSilence(20000, 401));
  TEST_ASSERT_EQUAL_INT16(0, fadeTowardSilence(20000, 0xFFFFFFFFu));
  TEST_ASSERT_EQUAL_INT16(-16000, fadeTowardSilence(-32000, 200));
}

int main() {
  UNITY_BEGIN();
  RUN_TEST(test_command_numbers_and_their_limits);
  RUN_TEST(test_display_rows);
  RUN_TEST(test_lamp_patterns);
  RUN_TEST(test_button_short_and_long_press);
  RUN_TEST(test_button_debounce);
  RUN_TEST(test_ring_full_and_wrapping);
  RUN_TEST(test_speech_samples);
  RUN_TEST(test_speech_fades_out);
  return UNITY_END();
}
