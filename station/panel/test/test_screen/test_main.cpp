// The OLED over a fake display: what each state shows, how often it is redrawn and probed, and a display that is
// unplugged and plugged back in.
#include "../fakes.h"

using namespace panel;

void setUp() {}
void tearDown() {}

struct Rig {
  FakeOled oled;                // the display
  StationScreen screen{oled};   // under test
  uint32_t t = 1000;            // now, ms
  std::string air;              // the bottom line
  uint32_t revision = 0;        // and its revision

  void pass() { screen.poll(t, air.c_str(), revision); }
  void run(uint32_t ms) {
    for (uint32_t i = 0; i < ms; i += 10) {
      t += 10;
      pass();
    }
  }
  void walkTo(uint32_t to) {
    while (to - t > 60000) {
      uint32_t left = to - t - 30000;
      t += left > 0x40000000u ? 0x40000000u : left;
      run(200);
    }
    run((to - t) / 10 * 10);
  }
  const Picture &last() {
    TEST_ASSERT_TRUE(!oled.drawn.empty());
    return oled.drawn.back();
  }
  // Runs long enough for a pending redraw and checks the whole picture.
  void expect(const char *title, const char *b1, const char *b2, const char *b3, const char *b4) {
    run(200);
    const Picture &p = last();
    TEST_ASSERT_EQUAL_STRING(title, p.title.c_str());
    const char *body[4] = {b1, b2, b3, b4};
    for (int i = 0; i < 4; i++) TEST_ASSERT_EQUAL_STRING(body[i], p.body[i].c_str());
    TEST_ASSERT_EQUAL_STRING(air.c_str(), p.air.c_str());
  }
};

static Screen words(const char *a, const char *b, const char *c, const char *d, const char *e) {
  Screen s = {};
  const char *in[5] = {a, b, c, d, e};
  for (int i = 0; i < 5; i++) strncpy(s.rows[i], in[i], sizeof s.rows[i] - 1);
  return s;
}

static void test_waiting_for_the_pc_at_boot() {
  Rig r;
  r.pass();
  TEST_ASSERT_EQUAL(1, r.oled.starts);
  TEST_ASSERT_TRUE(r.screen.offline());
  r.screen.setRow(0, "not yet");  // no "L" yet: the station's rows are not shown
  r.screen.setOffline(true);
  r.expect("Waiting for PC", "", "", "", "");
}

static void test_the_stations_rows_then_offline() {
  Rig r;
  r.screen.setRow(0, "Title");
  r.screen.setRow(1, "one");
  r.screen.setRow(2, "two");
  r.screen.setRow(3, "three");
  r.screen.setRow(4, "four");
  r.screen.setOffline(false);
  TEST_ASSERT_FALSE(r.screen.offline());
  r.expect("Title", "one", "two", "three", "four");
  r.screen.setRow(2, "");
  r.expect("Title", "one", "", "three", "four");
  r.screen.setOffline(true);
  TEST_ASSERT_TRUE(r.screen.offline());
  r.expect("Station offline", "Check PC / USB cable", "", "", "");
  r.screen.setOffline(false);
  r.expect("Title", "one", "", "three", "four");
}

static void test_wifi_words_while_offline_only() {
  const Screen w = words("No Weigh Station", "service", "Wi-Fi: joining", "Net: Home", "row4");
  Rig r;
  r.pass();
  r.screen.setWifi(true, w);
  r.expect("No Weigh Station", "service", "Wi-Fi: joining", "Net: Home", "row4");
  r.screen.setWifi(true, words("No Weigh Station", "service", "Wi-Fi: connected", "Net: Home", "row4"));
  r.expect("No Weigh Station", "service", "Wi-Fi: connected", "Net: Home", "row4");
  const size_t drawn = r.oled.drawn.size();
  for (int i = 0; i < 50; i++) {  // the loop says the same words on every pass
    r.screen.setWifi(true, words("No Weigh Station", "service", "Wi-Fi: connected", "Net: Home", "row4"));
    r.run(100);
  }
  TEST_ASSERT_EQUAL(drawn, r.oled.drawn.size());
  r.screen.setWifi(false, w);
  r.expect("Waiting for PC", "", "", "", "");

  r.screen.setRow(0, "Title");
  r.screen.setOffline(false);
  r.run(200);
  const size_t online = r.oled.drawn.size();
  r.screen.setWifi(true, w);
  r.run(500);
  TEST_ASSERT_EQUAL(online, r.oled.drawn.size());  // a talking station keeps the screen
  r.screen.setOffline(true);
  r.expect("No Weigh Station", "service", "Wi-Fi: joining", "Net: Home", "row4");
  r.screen.setWifi(false, w);
  r.expect("Station offline", "Check PC / USB cable", "", "", "");
}

static void test_rows_are_cut_and_bounded() {
  Rig r;
  r.screen.setOffline(false);
  const std::string full = repeat('a', 40);
  r.screen.setRow(1, (full + "bbbb").c_str());
  r.screen.setRow(-1, "x");
  r.screen.setRow(5, "x");
  r.expect("", full.c_str(), "", "", "");
  const size_t drawn = r.oled.drawn.size();
  r.screen.setRow(1, full.c_str());  // the same row again
  r.screen.setRow(1, (full + "cc").c_str());
  r.run(500);
  TEST_ASSERT_EQUAL(drawn, r.oled.drawn.size());
}

static void test_room_air_is_the_bottom_line() {
  Rig r;
  r.run(200);
  r.air = "22.7\xb0" "C";
  r.revision++;
  r.expect("Waiting for PC", "", "", "", "");
  r.air = "";
  r.revision++;
  r.expect("Waiting for PC", "", "", "", "");
}

static void test_at_most_10_redraws_a_second() {
  Rig r;
  r.screen.setOffline(false);
  r.run(200);
  char text[8];
  const size_t before = r.oled.drawn.size();
  for (int i = 0; i < 100; i++) {  // a change every 10 ms for a second
    snprintf(text, sizeof text, "%d", i);
    r.screen.setRow(1, text);
    r.run(10);
  }
  const size_t n = r.oled.drawn.size() - before;
  TEST_ASSERT_TRUE(n >= 9 && n <= 11);
  r.run(200);
  TEST_ASSERT_EQUAL_STRING("99", r.last().body[0].c_str());  // the last change is not lost

  r.screen.setRow(1, "a");
  r.run(10);
  const size_t at_ = r.oled.drawn.size();
  r.screen.setRow(1, "b");
  r.run(80);
  TEST_ASSERT_EQUAL(at_, r.oled.drawn.size());
  r.run(30);
  TEST_ASSERT_EQUAL(at_ + 1, r.oled.drawn.size());
}

static void test_a_quiet_display_is_probed_every_2_s() {
  Rig r;
  r.run(200);
  const int probes = r.oled.probes;
  const size_t drawn = r.oled.drawn.size();
  r.run(20000);
  TEST_ASSERT_INT_WITHIN(1, 10, r.oled.probes - probes);
  TEST_ASSERT_EQUAL(drawn, r.oled.drawn.size());
  TEST_ASSERT_EQUAL(1, r.oled.starts);
}

static void test_no_display_at_boot() {
  Rig r;
  r.oled.present = false;
  r.pass();
  r.run(90000);
  TEST_ASSERT_INT_WITHIN(1, 4, r.oled.probes);  // one look every 30 s
  TEST_ASSERT_EQUAL(0, r.oled.starts);
  TEST_ASSERT_EQUAL(0, r.oled.drawn.size());
  r.oled.present = true;
  r.run(30000);
  TEST_ASSERT_EQUAL(1, r.oled.starts);
  r.expect("Waiting for PC", "", "", "", "");
}

static void test_unplugged_and_back() {
  Rig r;
  r.screen.setOffline(false);
  r.screen.setRow(0, "Title");
  r.run(200);
  r.oled.present = false;
  r.run(2100);  // the probe notices
  r.oled.present = true;
  r.run(2000);  // first look 2 s after the loss
  TEST_ASSERT_EQUAL(2, r.oled.starts);
  r.expect("Title", "", "", "", "");

  r.oled.present = false;
  r.run(10000);
  const int probes = r.oled.probes;
  r.run(90000);
  TEST_ASSERT_INT_WITHIN(1, 3, r.oled.probes - probes);  // then every 30 s
  r.oled.present = true;
  const size_t drawn = r.oled.drawn.size();
  r.run(30100);
  TEST_ASSERT_EQUAL(3, r.oled.starts);
  TEST_ASSERT_EQUAL(drawn + 1, r.oled.drawn.size());  // drawn again although nothing changed
}

// A change that meets an unplugged display is not drawn into the void; it appears once the display is back.
static void test_a_change_while_unplugged() {
  Rig r;
  r.screen.setOffline(false);
  r.run(200);
  r.oled.present = false;
  r.screen.setRow(0, "new");
  const size_t drawn = r.oled.drawn.size();
  r.run(1000);
  TEST_ASSERT_EQUAL(drawn, r.oled.drawn.size());
  r.oled.present = true;
  r.run(3000);
  TEST_ASSERT_EQUAL_STRING("new", r.last().title.c_str());
}

// Runs until the display is asked again; returns when.
static uint32_t nextProbe(Rig &r) {
  const int probes = r.oled.probes;
  for (int i = 0; i < 5000 && r.oled.probes == probes; i++) r.run(10);
  TEST_ASSERT_EQUAL(probes + 1, r.oled.probes);
  return r.t;
}

static void test_probe_and_retry_times() {
  Rig r;
  r.run(200);
  uint32_t last = nextProbe(r);
  for (int i = 0; i < 3; i++) {  // a display that works: every 2 s
    const uint32_t now = nextProbe(r);
    TEST_ASSERT_EQUAL_UINT32(StationScreen::PROBE_MS, now - last);
    last = now;
  }
  r.oled.present = false;
  last = nextProbe(r);  // found gone
  uint32_t now = nextProbe(r);
  TEST_ASSERT_EQUAL_UINT32(StationScreen::PROBE_MS, now - last);  // looked for 2 s later
  for (int i = 0; i < 3; i++) {                                   // then every 30 s
    last = now;
    now = nextProbe(r);
    TEST_ASSERT_EQUAL_UINT32(StationScreen::ABSENT_MS, now - last);
  }
}

// One picture for one new reading, not one every 100 ms from then on.
static void test_new_air_is_drawn_once() {
  Rig r;
  r.run(200);
  const size_t drawn = r.oled.drawn.size();
  r.air = "22.7\xb0" "C";
  r.revision++;
  r.run(1000);
  TEST_ASSERT_EQUAL(drawn + 1, r.oled.drawn.size());
}

static void test_across_the_clock_wrap() {
  Rig r;
  r.screen.setOffline(false);
  r.run(200);
  r.walkTo(0xFFFFFFFFu - 5000);
  const int probes = r.oled.probes;
  r.run(20000);
  TEST_ASSERT_INT_WITHIN(1, 10, r.oled.probes - probes);
  r.walkTo(0xFFFFFFFFu - 50);
  r.screen.setRow(0, "over");
  r.run(200);
  TEST_ASSERT_EQUAL_STRING("over", r.last().title.c_str());
  r.walkTo(0xFFFFFFFFu - 1000);
  r.oled.present = false;
  const int before = r.oled.probes;
  while (r.oled.probes == before) r.run(10);  // the probe that finds it gone, before the wrap
  r.oled.present = true;
  r.run(2000);  // looked for 2 s later, after the wrap
  TEST_ASSERT_EQUAL(2, r.oled.starts);

  r.walkTo(0xFFFFFFFFu - 40000);
  r.oled.present = false;
  r.run(10000);
  const int looks = r.oled.probes;
  r.run(90000);  // absent across the wrap: still one look every 30 s
  TEST_ASSERT_TRUE_MESSAGE(r.t < 100000, "the clock did not wrap");
  TEST_ASSERT_INT_WITHIN(1, 3, r.oled.probes - looks);
}

int main() {
  UNITY_BEGIN();
  RUN_TEST(test_waiting_for_the_pc_at_boot);
  RUN_TEST(test_the_stations_rows_then_offline);
  RUN_TEST(test_wifi_words_while_offline_only);
  RUN_TEST(test_rows_are_cut_and_bounded);
  RUN_TEST(test_room_air_is_the_bottom_line);
  RUN_TEST(test_at_most_10_redraws_a_second);
  RUN_TEST(test_a_quiet_display_is_probed_every_2_s);
  RUN_TEST(test_no_display_at_boot);
  RUN_TEST(test_unplugged_and_back);
  RUN_TEST(test_a_change_while_unplugged);
  RUN_TEST(test_probe_and_retry_times);
  RUN_TEST(test_new_air_is_drawn_once);
  RUN_TEST(test_across_the_clock_wrap);
  return UNITY_END();
}
