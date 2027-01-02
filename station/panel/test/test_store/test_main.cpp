// The stored Wi-Fi set-up: the bytes in NVS, and that no failed or interrupted write ever leaves a mix of two sets.
#include "../fakes.h"

using namespace panel;

void setUp() {}
void tearDown() {}

static const char *const OTHER_FP =
    "ffeeddccbbaa99887766554433221100ffeeddccbbaa99887766554433221100";  // of the second station
static const char *const OTHER_TOKEN = "ffffffffffffffffffffffffffffffff";  // and its token

static Settings otherSettings() { return setUp_("CFG WIFI 43616665 -", linkLine("10.0.0.9", "443", OTHER_FP, OTHER_TOKEN)); }
static Settings wifiOnly() { return setUp_("CFG WIFI 4c6162 7365637265743132", ""); }
static Settings linkOnly() { return setUp_(nullptr, linkLine("hub", "1", OTHER_FP, TOKEN)); }

static Settings load(FakeStore &kv) {
  Settings s = otherSettings();  // whatever was in it before must not survive
  loadSettings(kv, s);
  return s;
}

// The bytes firmware 14 wrote: a changed key or encoding loses every panel's Wi-Fi set-up at the update.
static std::map<std::string, std::string> stored14(char slot) {
  const std::string p = std::string(1, slot) + "_";
  return {{"act", std::string(1, slot)},     {p + "ssid", "Home"},   {p + "pass", "password"},
          {p + "addr", "station.lan"},       {p + "port", "\xfb\x20"}, {p + "fp", FP},
          {p + "token", TOKEN}};
}

static void test_same_bytes_as_firmware_14() {
  FakeStore kv;
  TEST_ASSERT_TRUE(storeSettings(kv, fullSettings()));
  TEST_ASSERT_TRUE(kv.data == stored14('a'));
  TEST_ASSERT_TRUE(storeSettings(kv, fullSettings()));  // the next save uses the other slot and empties the first
  TEST_ASSERT_TRUE(kv.data == stored14('b'));
  TEST_ASSERT_TRUE(storeSettings(kv, fullSettings()));
  TEST_ASSERT_TRUE(kv.data == stored14('a'));
  for (char slot : {'a', 'b'}) {
    FakeStore old;
    old.data = stored14(slot);
    Settings s;
    TEST_ASSERT_TRUE(loadSettings(old, s));
    TEST_ASSERT_TRUE(same(fullSettings(), s));
    TEST_ASSERT_TRUE(s.configured());
  }
}

// What is saved is what comes back after a restart, whatever was stored before.
static void test_every_kind_of_set_comes_back() {
  const Settings sets[] = {fullSettings(), otherSettings(), wifiOnly(), linkOnly()};
  FakeStore kv;
  for (const Settings &first : sets) {
    for (const Settings &next : sets) {
      TEST_ASSERT_TRUE(storeSettings(kv, first));
      TEST_ASSERT_TRUE(storeSettings(kv, next));
      Settings s;
      TEST_ASSERT_TRUE(loadSettings(kv, s));
      TEST_ASSERT_TRUE(same(next, s));
    }
  }
}

// A damaged or empty store must read as "not set up", never as half a station.
static void test_unusable_contents() {
  FakeStore empty;
  Settings s = fullSettings();
  TEST_ASSERT_FALSE(loadSettings(empty, s));
  TEST_ASSERT_TRUE(same(Settings(), s));
  for (const char *marker : {"", "n", "c", "ab"}) {
    FakeStore kv;
    kv.data = stored14('a');
    kv.data["act"] = marker;
    s = fullSettings();
    TEST_ASSERT_FALSE_MESSAGE(loadSettings(kv, s), marker);
    TEST_ASSERT_TRUE_MESSAGE(same(Settings(), s), marker);
  }
  // one field missing or the wrong size: the station part is not used at all
  static const char *const FIELD[] = {"a_addr", "a_port", "a_fp", "a_token"};
  for (const char *field : FIELD) {
    for (int cut = 0; cut < 2; cut++) {
      FakeStore kv;
      kv.data = stored14('a');
      if (cut && strcmp(field, "a_addr") != 0) kv.data[field].resize(kv.data[field].size() - 1);
      else kv.data.erase(field);
      TEST_ASSERT_TRUE(loadSettings(kv, s));
      TEST_ASSERT_FALSE_MESSAGE(s.hasLink, field);
      TEST_ASSERT_EQUAL_STRING_MESSAGE("", s.addr, field);
      TEST_ASSERT_EQUAL_STRING_MESSAGE("", s.token, field);
      TEST_ASSERT_EQUAL_UINT16_MESSAGE(0, s.port, field);
      TEST_ASSERT_TRUE_MESSAGE(s.hasWifi, field);
    }
  }
}

// A store as it may be found before a save: what is in it and what it reads as.
struct Before {
  const char *name;  // for the failure message
  FakeStore kv;      // its contents
};

static std::vector<Before> starts() {
  std::vector<Before> all;
  all.push_back({"empty", FakeStore()});
  Before a{"live in a", FakeStore()};
  storeSettings(a.kv, fullSettings());
  all.push_back(a);
  Before b{"live in b", a.kv};
  storeSettings(b.kv, otherSettings());
  all.push_back(b);
  Before junk{"live in a, a cut-off save left in b", a.kv};  // a password must not be picked up from these
  for (const auto &kv : stored14('b'))
    if (kv.first != "act") junk.kv.data[kv.first] = kv.second;
  all.push_back(junk);
  Before cleared{"cleared", a.kv};
  storeSettings(cleared.kv, Settings());
  all.push_back(cleared);
  Before half{"network only", FakeStore()};
  storeSettings(half.kv, wifiOnly());
  all.push_back(half);
  return all;
}

// Power lost, or one write failing, at every write of a save: the panel keeps the old set or has the new one, and says
// OK only for the new one.
static void test_a_save_cut_at_every_write_never_mixes() {
  const Settings news[] = {fullSettings(), otherSettings(), wifiOnly(), linkOnly()};
  for (const Before &before : starts()) {
    for (const Settings &next : news) {
      FakeStore dry = before.kv;
      dry.arm(-1, false);
      TEST_ASSERT_TRUE(storeSettings(dry, next));
      const int total = dry.writes;
      FakeStore start = before.kv;
      const Settings old = load(start);
      for (int n = 0; n < total; n++) {
        for (bool cut : {false, true}) {
          FakeStore kv = before.kv;
          kv.arm(n, cut);
          bool ok = storeSettings(kv, next);
          kv.arm(-1, false);  // the restart
          const char *name = at(before.name, n * 2 + cut);
          TEST_ASSERT_TRUE_MESSAGE(same(ok ? next : old, load(kv)), name);
          TEST_ASSERT_TRUE_MESSAGE(storeSettings(kv, next), name);  // and the next try works
          TEST_ASSERT_TRUE_MESSAGE(same(next, load(kv)), name);
        }
      }
    }
  }
}

// Power lost at every write of a clear: the old set or nothing, never a mix, and OK only when everything is gone.
static void test_a_clear_cut_at_every_write() {
  for (const Before &before : starts()) {
    FakeStore dry = before.kv;
    dry.arm(-1, false);
    TEST_ASSERT_TRUE(storeSettings(dry, Settings()));
    TEST_ASSERT_TRUE_MESSAGE(same(Settings(), load(dry)), before.name);
    TEST_ASSERT_TRUE_MESSAGE(dry.data.size() <= 1, before.name);  // no password or token is kept
    const int total = dry.writes;
    FakeStore start = before.kv;
    const Settings old = load(start);
    for (int n = 0; n < total; n++) {
      for (bool cut : {false, true}) {
        FakeStore kv = before.kv;
        kv.arm(n, cut);
        bool ok = storeSettings(kv, Settings());
        kv.arm(-1, false);
        const char *name = at(before.name, n * 2 + cut);
        TEST_ASSERT_FALSE_MESSAGE(ok, name);
        Settings now = load(kv);
        TEST_ASSERT_TRUE_MESSAGE(same(Settings(), now) || same(old, now), name);
        TEST_ASSERT_TRUE_MESSAGE(storeSettings(kv, Settings()), name);
        TEST_ASSERT_TRUE_MESSAGE(same(Settings(), load(kv)), name);
        TEST_ASSERT_TRUE_MESSAGE(kv.data.size() <= 1, name);
      }
    }
  }
}

int main() {
  UNITY_BEGIN();
  RUN_TEST(test_same_bytes_as_firmware_14);
  RUN_TEST(test_every_kind_of_set_comes_back);
  RUN_TEST(test_unusable_contents);
  RUN_TEST(test_a_save_cut_at_every_write_never_mixes);
  RUN_TEST(test_a_clear_cut_at_every_write);
  return UNITY_END();
}
