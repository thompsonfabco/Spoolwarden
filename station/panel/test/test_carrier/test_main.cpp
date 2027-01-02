// What is read from one carrier (lines, then speech bytes, and M1: a speech block is given up), a lamp's mode and the
// "last heard from" mark.
#include "../fakes.h"
#include "panel_carrier.h"
#include "panel_core.h"

using namespace panel;

void setUp() {}
void tearDown() {}

// Feeds text at one time and writes down what came out: "[line]", "!" for too long, one "a" per speech byte.
static std::string feed(Carrier &c, const std::string &text, uint32_t now) {
  std::string out;
  for (char ch : text) {
    switch (c.feed(ch, now)) {
      case Carrier::Line: out += std::string("[") + c.reader.buf + "]"; break;
      case Carrier::TooLong: out += "!"; break;
      case Carrier::Audio: out += "a"; break;
      default: break;
    }
  }
  return out;
}

// Speech bytes look like anything: one read as a line would obey noise, one line read as speech would be lost.
static void test_speech_bytes_are_not_lines() {
  Carrier c;
  TEST_ASSERT_EQUAL_STRING("[A 6]", feed(c, "A 6\n", 100).c_str());
  c.expectAudio(6, 100);
  TEST_ASSERT_EQUAL_STRING("aaaaaa[?]", feed(c, std::string("?\n\r\0\xff\n", 6) + "?\n", 100).c_str());
  c.expectAudio(1024, 100);
  TEST_ASSERT_EQUAL_STRING((repeat('a', 1024) + "[V 5]").c_str(), feed(c, repeat('\n', 1024) + "V 5\n", 100).c_str());
}

// The block is the bytes right after the "A <n>" line end, as the station sends it; the next line follows it directly.
static void test_speech_starts_after_the_line_end() {
  Carrier c;
  TEST_ASSERT_EQUAL_STRING("[A 2]", feed(c, "A 2\n", 5).c_str());
  c.expectAudio(2, 5);
  TEST_ASSERT_EQUAL_STRING("aa[x]", feed(c, "12x\r\n", 5).c_str());
}

// M1: a station that stops inside a block must not have its next commands played as sound.
static void test_a_speech_block_is_given_up_after_500_ms_without_a_byte() {
  for (uint32_t start : STARTS) {
    for (uint32_t gap : {499u, 500u, 501u}) {
      Carrier c;
      c.expectAudio(1024, start);
      c.expire(start + gap);
      TEST_ASSERT_EQUAL_STRING_MESSAGE(gap < 500 ? "aa" : "[?]", feed(c, "?\n", start + gap).c_str(), at("no byte", gap));

      Carrier d;  // the wait counts from the latest byte, not from the "A" line
      d.expectAudio(10, start);
      feed(d, "123", start + 400);
      d.expire(start + 400 + gap);
      TEST_ASSERT_EQUAL_STRING_MESSAGE(gap < 500 ? "aa" : "[?]", feed(d, "?\n", start + 400 + gap).c_str(), at("after bytes", gap));
    }
    Carrier slow;  // 499 ms between bytes, for ever: nothing is given up
    slow.expectAudio(20, start);
    for (uint32_t i = 1; i <= 20; i++) {
      slow.expire(start + i * 499);
      TEST_ASSERT_EQUAL_STRING("a", feed(slow, "x", start + i * 499).c_str());
    }
    TEST_ASSERT_EQUAL_STRING("[?]", feed(slow, "?\n", start + 20 * 499).c_str());
  }
}

// With no block under way, the time passing must not disturb a line being collected.
static void test_expire_leaves_lines_alone() {
  Carrier c;
  feed(c, "V 1", 0);
  c.expire(100000);
  TEST_ASSERT_EQUAL_STRING("[V 10]", feed(c, "0\n", 100000).c_str());
}

// A cut line obeyed as if whole does the wrong thing; 256 is the longest the station sends.
static void test_long_lines_on_a_carrier() {
  Carrier c;
  TEST_ASSERT_EQUAL_STRING(("[" + repeat('x', 256) + "]").c_str(), feed(c, repeat('x', 256) + "\n", 0).c_str());
  TEST_ASSERT_EQUAL_STRING("![?]", feed(c, repeat('x', 257) + "\n?\n", 0).c_str());
}

// A lamp restarted by every repeated "L" (one a second) would never finish its three blinks.
static void test_lamp_keeps_its_start_when_the_mode_repeats() {
  for (uint32_t start : STARTS) {
    LampState l;
    TEST_ASSERT_FALSE(l.lit(start));
    l.set(3, start);
    TEST_ASSERT_TRUE(l.lit(start));
    TEST_ASSERT_FALSE(l.lit(start + 90));
    TEST_ASSERT_TRUE(l.lit(start + 180));
    l.set(3, start + 1000);
    TEST_ASSERT_FALSE(l.lit(start + 1000));
    l.set(5, start + 1001);  // out of range: ignored
    TEST_ASSERT_EQUAL(3, l.mode);
    TEST_ASSERT_EQUAL_UINT32(start, l.since);
    l.set(2, start + 2000);  // another mode starts its own pattern
    TEST_ASSERT_TRUE(l.lit(start + 2000));
    TEST_ASSERT_TRUE(l.lit(start + 2249));
    TEST_ASSERT_FALSE(l.lit(start + 2250));
    l.set(0, start + 3000);
    TEST_ASSERT_FALSE(l.lit(start + 3000));
    l.set(3, start + 4000);  // three blinks again after a change
    TEST_ASSERT_TRUE(l.lit(start + 4000));
    l.set(4, start + 5000);
    TEST_ASSERT_EQUAL(4, l.mode);
  }
}

// This mark decides when the lamps go dark and when USB stops winning: 5 s, not before, also across the wrap.
static void test_heartbeat_window() {
  for (uint32_t start : STARTS) {
    Heartbeat h;
    TEST_ASSERT_FALSE(h.within(start, 5000));
    TEST_ASSERT_FALSE(h.within(0, 5000));
    h.mark(start);
    TEST_ASSERT_TRUE(h.within(start, 5000));
    TEST_ASSERT_TRUE(h.within(start + 4999, 5000));
    TEST_ASSERT_TRUE(h.within(start + 5000, 5000));
    TEST_ASSERT_FALSE(h.within(start + 5001, 5000));
    h.mark(start + 4000);
    TEST_ASSERT_TRUE(h.within(start + 9000, 5000));
    h.forget();
    TEST_ASSERT_FALSE(h.within(start + 4000, 5000));
  }
}

// A mark found too old stays forgotten: when the clock comes round to it again (49.7 days) it must not look recent, or
// a cable long silent would count as active and close the Wi-Fi link.
static void test_a_stale_mark_does_not_come_back_after_the_wrap() {
  for (uint32_t start : STARTS) {
    Heartbeat h;
    TEST_ASSERT_FALSE(h.stillWithin(start, 5000));
    h.mark(start);
    TEST_ASSERT_TRUE(h.stillWithin(start, 5000));
    TEST_ASSERT_TRUE(h.stillWithin(start + 5000, 5000));
    TEST_ASSERT_TRUE(h.heard);
    TEST_ASSERT_FALSE(h.stillWithin(start + 5001, 5000));
    TEST_ASSERT_FALSE(h.heard);
    TEST_ASSERT_FALSE(h.stillWithin(start, 5000));  // 2^32 ms after the mark
    TEST_ASSERT_FALSE(h.stillWithin(start + 100, 5000));
    h.mark(start + 200);  // heard again: counts again
    TEST_ASSERT_TRUE(h.stillWithin(start + 300, 5000));
  }
}

int main() {
  UNITY_BEGIN();
  RUN_TEST(test_speech_bytes_are_not_lines);
  RUN_TEST(test_speech_starts_after_the_line_end);
  RUN_TEST(test_a_speech_block_is_given_up_after_500_ms_without_a_byte);
  RUN_TEST(test_expire_leaves_lines_alone);
  RUN_TEST(test_long_lines_on_a_carrier);
  RUN_TEST(test_lamp_keeps_its_start_when_the_mode_repeats);
  RUN_TEST(test_heartbeat_window);
  RUN_TEST(test_a_stale_mark_does_not_come_back_after_the_wrap);
  return UNITY_END();
}
