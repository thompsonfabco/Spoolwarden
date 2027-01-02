// The beeper's timing and the speech playback: counts, the gap, answers to the buttons, volume, the fade when the queue
// runs empty and a full queue.
#include <vector>
#include "../fakes.h"
#include "panel_beeper.h"
#include "panel_speech.h"

using namespace panel;

void setUp() {}
void tearDown() {}

// One sounding as the loop drives it.
struct Beep {
  uint32_t from, to;  // when it started and ended
  uint16_t hz;        // its pitch
};

// Runs the beeper for `ms`, 1 ms a pass, in the order the loop uses.
static std::vector<Beep> play(Beeper &b, uint32_t t, uint32_t ms) {
  std::vector<Beep> out;
  bool on = false;
  for (uint32_t i = 0; i <= ms; i++, t++) {
    if (on && b.over(t)) {
      on = false;
      out.back().to = t;
    }
    if (b.start(t)) {
      on = true;
      out.push_back(Beep{t, t, b.hz});
    }
  }
  TEST_ASSERT_FALSE_MESSAGE(on, "still sounding");
  return out;
}

static void test_counts_lengths_and_the_gap() {
  for (uint32_t start : STARTS) {
    for (int count = 1; count <= 5; count++) {
      Beeper b;
      b.ask(1000, 120, (uint8_t)count, start);
      const std::vector<Beep> beeps = play(b, start, 10000);
      TEST_ASSERT_EQUAL(count, beeps.size());
      TEST_ASSERT_EQUAL_UINT32(start, beeps[0].from);
      for (size_t i = 0; i < beeps.size(); i++) {
        TEST_ASSERT_EQUAL(1000, beeps[i].hz);
        TEST_ASSERT_EQUAL_UINT32(120, beeps[i].to - beeps[i].from);
        if (i) TEST_ASSERT_EQUAL_UINT32(60, beeps[i].from - beeps[i - 1].to);
      }
    }
  }
}

static void test_a_new_beep_replaces_the_queued_ones() {
  for (uint32_t start : STARTS) {
    Beeper b;
    b.ask(1000, 100, 5, start);
    TEST_ASSERT_TRUE(b.start(start));
    b.ask(2000, 30, 2, start + 20);
    const std::vector<Beep> beeps = play(b, start + 20, 5000);
    TEST_ASSERT_EQUAL(2, beeps.size());
    TEST_ASSERT_EQUAL_UINT32(start + 20, beeps[0].from);
    TEST_ASSERT_EQUAL(2000, beeps[0].hz);
    TEST_ASSERT_EQUAL_UINT32(30, beeps[1].to - beeps[1].from);
  }
}

static void test_nothing_asked_nothing_sounds() {
  Beeper b;
  TEST_ASSERT_EQUAL(0, play(b, 0, 1000).size());
  TEST_ASSERT_EQUAL(0, play(b, 0xFFFFFF00u, 1000).size());
}

static void test_the_panels_answers_to_its_buttons() {
  static const struct {
    char kind;     // short or long press
    bool offline;  // no station
    int hz, ms;    // the beep; 0: none
  } CASES[] = {{'P', true, 350, 180}, {'L', true, 350, 180}, {'L', false, 2400, 45}, {'P', false, 0, 0}};
  for (const auto &c : CASES) {
    Beeper b;
    b.forPress(c.kind, c.offline, 5000);
    const std::vector<Beep> beeps = play(b, 5000, 2000);
    TEST_ASSERT_EQUAL(c.hz ? 1 : 0, beeps.size());
    if (!c.hz) continue;
    TEST_ASSERT_EQUAL(c.hz, beeps[0].hz);
    TEST_ASSERT_EQUAL_UINT32(c.ms, beeps[0].to - beeps[0].from);
  }
}

// n frames; both slots of each must carry the same sample.
static std::vector<int> take(Speech &s, size_t n) {
  std::vector<int16_t> frames(2 * n + 2, 12345);
  s.fill(frames.data(), n);
  std::vector<int> out;
  for (size_t i = 0; i < n; i++) {
    TEST_ASSERT_EQUAL_INT16(frames[2 * i], frames[2 * i + 1]);
    out.push_back(frames[2 * i]);
  }
  TEST_ASSERT_EQUAL_INT16(12345, frames[2 * n]);
  return out;
}

static void test_silence_before_any_speech() {
  static Speech s;
  for (int v : take(s, 1000)) TEST_ASSERT_EQUAL(0, v);
}

static void test_volume() {
  static const struct {
    int volume;           // percent
    int high, mid, low;  // what 255, 128 and 0 become: (sample - 128) * 256 * volume / 100
  } CASES[] = {{0, 0, 0, 0}, {50, 16256, 0, -16384}, {100, 32512, 0, -32768}, {10, 3251, 0, -3276}};
  for (const auto &c : CASES) {
    Speech s;
    s.volume = (uint8_t)c.volume;
    s.push(255);
    s.push(128);
    s.push(0);
    const std::vector<int> out = take(s, 3);
    TEST_ASSERT_EQUAL(c.high, out[0]);
    TEST_ASSERT_EQUAL(c.mid, out[1]);
    TEST_ASSERT_EQUAL(c.low, out[2]);
  }
  Speech s;  // 50 until the station sends one
  s.push(255);
  TEST_ASSERT_EQUAL(16256, take(s, 1)[0]);
}

// When the queue runs empty the last sample fades to silence over 400 samples, whatever the size of the pieces.
static void test_the_fade_to_silence() {
  for (int sample : {255, 0}) {
    Speech s;
    s.volume = 100;
    s.push((uint8_t)sample);
    const int last = take(s, 1)[0];
    std::vector<int> out;
    while (out.size() < 640)
      for (int v : take(s, 64)) out.push_back(v);
    for (int k = 0; k < 400; k++) TEST_ASSERT_INT_WITHIN(1, last * (400 - k) / 400, out[k]);
    TEST_ASSERT_TRUE(abs(out[399]) > 0);
    for (size_t k = 400; k < out.size(); k++) TEST_ASSERT_EQUAL(0, out[k]);
  }
}

static void test_speech_after_a_fade_and_in_the_middle_of_one() {
  Speech s;
  s.volume = 100;
  s.push(255);
  take(s, 1000);  // faded out
  s.push(0);
  TEST_ASSERT_EQUAL(-32768, take(s, 1)[0]);
  take(s, 200);  // half way
  s.push(255);
  TEST_ASSERT_EQUAL(32512, take(s, 1)[0]);
  const std::vector<int> out = take(s, 401);  // and a whole fade again
  TEST_ASSERT_INT_WITHIN(1, 32512 / 2, out[200]);
  TEST_ASSERT_EQUAL(0, out[400]);
}

// A full queue (8,191 samples, about 1 s) drops what comes next and keeps what it has, in order.
static void test_a_full_queue() {
  static Speech s;
  s.volume = 100;
  for (int i = 0; i < 8191; i++) s.push((uint8_t)(1 + i % 200));
  for (int i = 0; i < 500; i++) s.push(255);
  const std::vector<int> out = take(s, 8191);
  for (int i = 0; i < 8191; i++) TEST_ASSERT_EQUAL((1 + i % 200 - 128) * 256, out[i]);
  const int last = out.back();
  TEST_ASSERT_EQUAL(last, take(s, 1)[0]);  // the fade starts from it: nothing of the dropped bytes
  s.push(200);
  TEST_ASSERT_EQUAL(72 * 256, take(s, 1)[0]);
}

int main() {
  UNITY_BEGIN();
  RUN_TEST(test_counts_lengths_and_the_gap);
  RUN_TEST(test_a_new_beep_replaces_the_queued_ones);
  RUN_TEST(test_nothing_asked_nothing_sounds);
  RUN_TEST(test_the_panels_answers_to_its_buttons);
  RUN_TEST(test_silence_before_any_speech);
  RUN_TEST(test_volume);
  RUN_TEST(test_the_fade_to_silence);
  RUN_TEST(test_speech_after_a_fade_and_in_the_middle_of_one);
  RUN_TEST(test_a_full_queue);
  return UNITY_END();
}
