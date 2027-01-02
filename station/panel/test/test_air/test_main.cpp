// Room air over a fake bus: which chips are found and how they are set up, the "AIR" line and the screen's bottom line,
// and chips that go, come back or come late. Expected values come from the data sheets' floating-point formulas.
#include <math.h>
#include "../fakes.h"
#include "panel_air.h"

using namespace panel;

void setUp() {}
void tearDown() {}

// Bosch's worked example (BMP280 data sheet 3.12) for T1-T3 and P1-P9, and a humidity set for a BME280.
static const int TP[12] = {27504, 26435, -1000, 36477, -10685, 3024, 2855, 140, -7, 15500, -14600, 6000};
static const int H1 = 75, H2 = 362, H3 = 0, H4 = 313, H5 = 50, H6 = 30;  // humidity trimming values
static const int32_t ADC_T = 519888, ADC_P = 415148, ADC_H = 30000;        // raw readings: 25.08 C, 1006.53 hPa

// A BME280 (id 0x60) or BMP280 (id 0x58): a register file behind an address pointer.
struct FakeBosch : FakeChip {
  uint8_t regs[256] = {0};     // its registers
  uint8_t pointer = 0;         // the register the next read starts at
  int deadRead = -1;           // a read starting here fails; -1: none
  std::vector<std::string> wrote;  // every register write, as (register, value)

  explicit FakeBosch(uint8_t id) {
    regs[0xD0] = id;
    for (int i = 0; i < 12; i++) put(0x88 + 2 * i, TP[i]);
    if (id == 0x60) {
      regs[0xA1] = H1;
      put(0xE1, H2);
      regs[0xE3] = H3;
      regs[0xE4] = H4 >> 4;
      regs[0xE5] = (H4 & 0x0F) | ((H5 & 0x0F) << 4);
      regs[0xE6] = H5 >> 4;
      regs[0xE7] = H6;
    }
    raw(ADC_T, ADC_P, ADC_H);
  }
  void put(int reg, int v) {
    regs[reg] = (uint8_t)v;
    regs[reg + 1] = (uint8_t)(v >> 8);
  }
  void put20(int reg, int32_t v) {
    regs[reg] = (uint8_t)(v >> 12);
    regs[reg + 1] = (uint8_t)(v >> 4);
    regs[reg + 2] = (uint8_t)(v << 4);
  }
  void raw(int32_t t, int32_t p, int32_t h) {
    put20(0xF7, p);
    put20(0xFA, t);
    regs[0xFD] = (uint8_t)(h >> 8);
    regs[0xFE] = (uint8_t)h;
  }
  bool write(const uint8_t *d, size_t n, uint32_t) override {
    if (n >= 1) pointer = d[0];
    if (n == 2) {
      regs[d[0]] = d[1];
      wrote.push_back(std::string((const char *)d, 2));
    }
    return true;
  }
  bool read(uint8_t *d, size_t n, uint32_t) override {
    if (pointer == deadRead) return false;
    for (size_t i = 0; i < n; i++) d[i] = regs[(uint8_t)(pointer + i)];
    return true;
  }
};

// An AHT20. The CRC is the data sheet's: polynomial 0x31, initial value 0xFF.
struct FakeAht : FakeChip {
  int32_t centiC = 2500;           // the temperature it measures
  int rhTenths = 500;              // and the humidity
  bool calibrated = true;          // status bit 3
  bool badCrc = false;             // the frame arrives damaged
  uint32_t triggeredAt = 0;        // when the last measurement began
  std::vector<std::string> wrote;  // every command with bytes

  bool write(const uint8_t *d, size_t n, uint32_t now) override {
    if (!n) return true;
    wrote.push_back(std::string((const char *)d, n));
    if (d[0] == 0xAC) triggeredAt = now;
    return true;
  }
  bool read(uint8_t *d, size_t n, uint32_t now) override {
    uint8_t f[7] = {(uint8_t)(calibrated ? 0x18 : 0x10)};
    if (now - triggeredAt < 80) f[0] |= 0x80;  // busy
    // raw values rounded up, so that the exact value comes back
    uint32_t h = (uint32_t)(((uint64_t)rhTenths * (1 << 20) + 999) / 1000);
    uint32_t t = (uint32_t)(((uint64_t)(centiC + 5000) * (1 << 20) + 19999) / 20000);
    f[1] = (uint8_t)(h >> 12);
    f[2] = (uint8_t)(h >> 4);
    f[3] = (uint8_t)((h << 4) | (t >> 16));
    f[4] = (uint8_t)(t >> 8);
    f[5] = (uint8_t)t;
    uint8_t crc = 0xFF;
    for (int i = 0; i < 6; i++) {
      crc ^= f[i];
      for (int b = 0; b < 8; b++) crc = (uint8_t)(crc & 0x80 ? (crc << 1) ^ 0x31 : crc << 1);
    }
    f[6] = badCrc ? (uint8_t)(crc ^ 1) : crc;
    memcpy(d, f, n < sizeof f ? n : sizeof f);
    return true;
  }
};

// A sensor under test with its bus; 10 ms a pass.
struct Rig {
  FakeBus bus;                     // clock and bus
  Air air{bus};                    // under test
  std::vector<std::string> lines;  // every "AIR" line
  std::vector<uint32_t> times;     // when each came

  void add(uint8_t addr, FakeChip &c) { bus.chips[addr] = &c; }
  void pass() {
    const char *line = air.poll(bus.t);
    if (line) {
      lines.push_back(line);
      times.push_back(bus.t);
    }
  }
  void run(uint32_t ms) {
    for (uint32_t i = 0; i < ms; i += 10) {
      bus.t += 10;
      pass();
    }
  }
  // Moves the clock far ahead in jumps the timers can follow.
  void walkTo(uint32_t t) {
    while (t - bus.t > 60000) {
      uint32_t left = t - bus.t - 30000;
      bus.t += left > 0x40000000u ? 0x40000000u : left;
      run(200);
    }
    run((t - bus.t) / 10 * 10);
  }
  // The latest line of a run of `ms`, "" when none came.
  std::string next(uint32_t ms = 11000) {
    const size_t before = lines.size();
    run(ms);
    return lines.size() > before ? lines.back() : "";
  }
};

// ---------- the data sheets' floating-point formulas ----------
static double refT(int32_t adc, double &fine) {
  double v1 = (adc / 16384.0 - TP[0] / 1024.0) * TP[1];
  double v2 = (adc / 131072.0 - TP[0] / 8192.0) * (adc / 131072.0 - TP[0] / 8192.0) * TP[2];
  fine = v1 + v2;
  return fine / 5120.0;
}
static double refHpa(int32_t adc, double fine) {
  double v1 = fine / 2.0 - 64000.0;
  double v2 = v1 * v1 * TP[8] / 32768.0 + v1 * TP[7] * 2.0;
  v2 = v2 / 4.0 + TP[6] * 65536.0;
  v1 = (TP[5] * v1 * v1 / 524288.0 + TP[4] * v1) / 524288.0;
  v1 = (1.0 + v1 / 32768.0) * TP[3];
  double p = (1048576.0 - adc - v2 / 4096.0) * 6250.0 / v1;
  p += (TP[11] * p * p / 2147483648.0 + p * TP[10] / 32768.0 + TP[9]) / 16.0;
  return p / 100.0;
}
static double refRh(int32_t adc, double fine) {
  double v = fine - 76800.0;
  v = (adc - (H4 * 64.0 + H5 / 16384.0 * v)) *
      (H2 / 65536.0 * (1.0 + H6 / 67108864.0 * v * (1.0 + H3 / 67108864.0 * v)));
  v *= 1.0 - H1 * v / 524288.0;
  return v < 0 ? 0 : v > 100 ? 100 : v;
}

static void expectLine(const std::string &line, double t, double rh, double hpa) {
  char a[16] = "", b[16] = "", c[16] = "";
  TEST_ASSERT_EQUAL_MESSAGE(3, sscanf(line.c_str(), "AIR %15s %15s %15s", a, b, c), line.c_str());
  TEST_ASSERT_TRUE_MESSAGE(fabs(atof(a) - t) < 0.02, line.c_str());
  if (rh < 0) TEST_ASSERT_EQUAL_STRING_MESSAGE("-", b, line.c_str());
  else TEST_ASSERT_TRUE_MESSAGE(fabs(atof(b) - rh) < 0.6, line.c_str());
  if (hpa < 0) TEST_ASSERT_EQUAL_STRING_MESSAGE("-", c, line.c_str());
  else TEST_ASSERT_TRUE_MESSAGE(fabs(atof(c) - hpa) < 0.05, line.c_str());
}

static void test_bmp280_alone() {
  for (uint8_t addr : {0x76, 0x77}) {
    FakeBosch bmp(0x58);
    Rig r;
    r.add(addr, bmp);
    TEST_ASSERT_EQUAL_STRING("", r.air.shown());
    const uint32_t revision = r.air.revision();
    r.run(200);
    TEST_ASSERT_EQUAL(1, r.lines.size());
    TEST_ASSERT_EQUAL_STRING("AIR 25.08 - 1006.53", r.lines[0].c_str());
    TEST_ASSERT_EQUAL_STRING("25.1\xb0" "C 1007hPa", r.air.shown());
    TEST_ASSERT_TRUE(r.air.revision() != revision);
    TEST_ASSERT_EQUAL(2, bmp.wrote.size());
    TEST_ASSERT_EQUAL_STRING_MESSAGE("\xf5", bmp.wrote[0].substr(0, 1).c_str(), "filter off first");
    TEST_ASSERT_EQUAL_HEX8(0x00, bmp.regs[0xF5]);
    TEST_ASSERT_TRUE(bmp.wrote[1] == std::string("\xf4\x25", 2));  // x1, x1, forced
  }
}

static void test_bme280() {
  FakeBosch bme(0x60);
  Rig r;
  r.add(0x76, bme);
  r.run(200);
  double fine;
  const double t = refT(ADC_T, fine);
  TEST_ASSERT_EQUAL(1, r.lines.size());
  expectLine(r.lines[0], t, refRh(ADC_H, fine), refHpa(ADC_P, fine));
  char want[40];
  snprintf(want, sizeof want, "25.1\xb0" "C %.0f%%RH 1007hPa", refRh(ADC_H, fine));
  TEST_ASSERT_EQUAL_STRING(want, r.air.shown());
  // humidity x1 has to be written before the measurement is started (data sheet 5.4.3)
  TEST_ASSERT_EQUAL(3, bme.wrote.size());
  TEST_ASSERT_TRUE(bme.wrote[0] == std::string("\xf2\x01", 2));
  TEST_ASSERT_TRUE(bme.wrote[1] == std::string("\xf5\x00", 2));
  TEST_ASSERT_TRUE(bme.wrote[2] == std::string("\xf4\x25", 2));
}

static void test_bmp280_with_aht20() {
  FakeBosch bmp(0x58);
  FakeAht aht;
  aht.centiC = 2000;
  aht.rhTenths = 615;
  Rig r;
  r.add(0x76, bmp);
  r.add(0x38, aht);
  r.run(200);
  TEST_ASSERT_EQUAL_STRING("AIR 25.08 61.5 1006.53", r.lines.at(0).c_str());  // the BMP280's temperature
  TEST_ASSERT_EQUAL_STRING("25.1\xb0" "C 62%RH 1007hPa", r.air.shown());
  TEST_ASSERT_EQUAL(1, aht.wrote.size());  // calibrated: no initialization
  TEST_ASSERT_TRUE(aht.wrote[0] == std::string("\xac\x33\x00", 3));
}

static void test_aht20_alone_and_negative_temperatures() {
  static const struct {
    int centiC;          // measured
    const char *line;    // the station's line
    const char *screen;  // the bottom line
  } CASES[] = {
      {2270, "AIR 22.70 61.0 -", "22.7\xb0" "C 61%RH"}, {-50, "AIR -0.50 61.0 -", "-0.5\xb0" "C 61%RH"},
      {-5, "AIR -0.05 61.0 -", "-0.1\xb0" "C 61%RH"},   {-4, "AIR -0.04 61.0 -", "0.0\xb0" "C 61%RH"},
      {-1255, "AIR -12.55 61.0 -", "-12.6\xb0" "C 61%RH"}, {5, "AIR 0.05 61.0 -", "0.1\xb0" "C 61%RH"},
  };
  for (const auto &c : CASES) {
    FakeAht aht;
    aht.centiC = c.centiC;
    aht.rhTenths = 610;
    Rig r;
    r.add(0x38, aht);
    r.run(200);
    TEST_ASSERT_EQUAL_STRING(c.line, r.lines.at(0).c_str());
    TEST_ASSERT_EQUAL_STRING(c.screen, r.air.shown());
  }
}

static void test_bosch_below_zero() {
  FakeBosch bmp(0x58);
  bmp.raw(400000, ADC_P, 0);
  Rig r;
  r.add(0x76, bmp);
  r.run(200);
  double fine;
  const double t = refT(400000, fine);
  TEST_ASSERT_TRUE(t < -12.0);
  expectLine(r.lines.at(0), t, -1, refHpa(ADC_P, fine));
  TEST_ASSERT_EQUAL('-', r.air.shown()[0]);
}

static void test_an_aht20_that_is_not_calibrated_is_initialized() {
  FakeAht aht;
  aht.calibrated = false;
  Rig r;
  r.add(0x38, aht);
  r.run(200);
  TEST_ASSERT_TRUE(aht.wrote.at(0) == std::string("\xbe\x08\x00", 3));
  TEST_ASSERT_TRUE(aht.wrote.at(1) == std::string("\xac\x33\x00", 3));
  TEST_ASSERT_TRUE(r.bus.waited >= 10);  // data sheet 5.4
  TEST_ASSERT_EQUAL(1, r.lines.size());
}

static void test_broken_trimming_values() {
  FakeBosch bmp(0x58);
  bmp.put(0x88 + 6, 0);  // P1 = 0
  Rig alone;
  alone.add(0x76, bmp);
  alone.run(25000);
  TEST_ASSERT_EQUAL(0, alone.lines.size());
  TEST_ASSERT_EQUAL_STRING("", alone.air.shown());

  FakeAht aht;
  Rig both;  // the AHT20's temperature then, and no pressure
  both.add(0x76, bmp);
  both.add(0x38, aht);
  both.run(200);
  TEST_ASSERT_EQUAL_STRING("AIR 25.00 50.0 -", both.lines.at(0).c_str());

  FakeBosch bme(0x60);
  bme.put(0x88 + 6, 0);
  Rig humid;
  humid.add(0x76, bme);
  humid.run(25000);
  TEST_ASSERT_EQUAL(0, humid.lines.size());
}

static void test_another_chip_at_the_address_is_left_alone() {
  FakeBosch other(0x55), bmp(0x58);
  Rig r;
  r.add(0x76, other);
  r.run(200);
  TEST_ASSERT_EQUAL(0, r.lines.size());
  TEST_ASSERT_EQUAL(0, other.wrote.size());
  Rig second;
  second.add(0x76, other);
  second.add(0x77, bmp);
  second.run(200);
  TEST_ASSERT_EQUAL(1, second.lines.size());
}

static void test_a_reading_every_10_s() {
  FakeBosch bmp(0x58);
  FakeAht aht;
  Rig r;
  r.add(0x76, bmp);
  r.add(0x38, aht);
  r.run(60000);
  TEST_ASSERT_TRUE(r.lines.size() >= 5);
  for (size_t i = 1; i < r.times.size(); i++) {
    TEST_ASSERT_UINT32_WITHIN(50, 10100, r.times[i] - r.times[i - 1]);
    TEST_ASSERT_EQUAL_STRING(r.lines[0].c_str(), r.lines[i].c_str());
  }
}

static void test_no_read_before_the_conversion_is_over() {
  FakeAht aht;
  Rig r;
  r.add(0x38, aht);
  r.pass();  // finds and triggers
  const uint32_t at_ = r.bus.t;
  r.bus.t = at_ + Air::CONVERT_MS - 1;
  r.pass();
  TEST_ASSERT_EQUAL(0, r.lines.size());
  r.bus.t = at_ + Air::CONVERT_MS;
  r.pass();
  TEST_ASSERT_EQUAL(1, r.lines.size());
}

static void test_damaged_aht20_frames_are_not_shown() {
  FakeAht aht;
  aht.badCrc = true;
  Rig r;
  r.add(0x38, aht);
  r.run(25000);
  TEST_ASSERT_EQUAL(0, r.lines.size());
  aht.badCrc = false;
  TEST_ASSERT_EQUAL_STRING("AIR 25.00 50.0 -", r.next().c_str());
}

static void test_nothing_there_is_looked_for_every_30_s() {
  FakeBosch bmp(0x58);
  bmp.present = false;
  Rig r;
  r.add(0x76, bmp);
  r.pass();
  const int perLook = r.bus.calls;
  TEST_ASSERT_TRUE(perLook > 0);
  r.bus.t += Air::LOOK_MS - 1;
  r.pass();
  TEST_ASSERT_EQUAL(perLook, r.bus.calls);
  r.bus.t += 1;
  r.pass();
  TEST_ASSERT_EQUAL(2 * perLook, r.bus.calls);
  bmp.present = true;
  TEST_ASSERT_EQUAL_STRING("AIR 25.08 - 1006.53", r.next(31000).c_str());
}

// M2: one chip of the pair missed at the first look is found later, while the other one answers.
static void test_a_chip_that_comes_late() {
  for (int late = 0; late < 2; late++) {
    FakeBosch bmp(0x58);
    FakeAht aht;
    FakeChip &missing = late ? static_cast<FakeChip &>(aht) : static_cast<FakeChip &>(bmp);
    missing.present = false;
    Rig r;
    r.add(0x76, bmp);
    r.add(0x38, aht);
    r.run(25000);
    TEST_ASSERT_EQUAL_STRING(late ? "AIR 25.08 - 1006.53" : "AIR 25.00 50.0 -", r.lines.back().c_str());
    missing.present = true;
    r.run(16000);  // the look 30 s after the first, then its reading
    TEST_ASSERT_EQUAL_STRING("AIR 25.08 50.0 1006.53", r.lines.back().c_str());
  }
}

// The second chip is looked for every 30 s, not on every pass, and not at all once both are there.
static void test_how_often_a_missing_chip_is_looked_for() {
  struct Counting : FakeChip {
    int probes = 0;  // address-only writes
    bool write(const uint8_t *, size_t n, uint32_t) override {
      if (!n) probes++;
      return false;
    }
    bool read(uint8_t *, size_t, uint32_t) override { return false; }
  } none;
  FakeBosch bme(0x60);
  Rig r;
  r.add(0x76, bme);
  r.add(0x38, none);
  r.run(300000);
  TEST_ASSERT_TRUE(none.probes >= 8 && none.probes <= 11);
}

// M3: a lost sensor takes its reading off the screen; it is shown again once the chip is back.
static void test_the_line_is_cleared_when_the_sensor_is_lost() {
  for (int kind = 0; kind < 3; kind++) {
    FakeBosch bosch(kind == 1 ? 0x60 : 0x58);
    FakeAht aht;
    FakeChip &chip = kind == 2 ? static_cast<FakeChip &>(aht) : static_cast<FakeChip &>(bosch);
    Rig r;
    r.add(kind == 2 ? 0x38 : 0x76, chip);
    r.run(200);
    TEST_ASSERT_TRUE(r.air.shown()[0] != 0);
    const uint32_t revision = r.air.revision();
    chip.present = false;
    const size_t lines = r.lines.size();
    for (int i = 0; i < 1100 && r.air.shown()[0]; i++) r.run(10);
    const int calls = r.bus.calls;  // as of the pass that lost it
    TEST_ASSERT_EQUAL(lines, r.lines.size());
    TEST_ASSERT_EQUAL_STRING_MESSAGE("", r.air.shown(), at("kind", kind));
    TEST_ASSERT_TRUE(r.air.revision() != revision);
    const uint32_t cleared = r.air.revision();
    r.run(Air::LOOK_MS - 100);
    TEST_ASSERT_EQUAL_MESSAGE(calls, r.bus.calls, at("looked for too soon", kind));
    r.run(70000);
    TEST_ASSERT_EQUAL(cleared, r.air.revision());  // nothing more to redraw
    chip.present = true;
    TEST_ASSERT_TRUE(r.next(31000) != "");
    TEST_ASSERT_TRUE(r.air.shown()[0] != 0);
  }
}

// Data registers that stop coming clear the line too.
static void test_a_failed_data_read_loses_the_sensor() {
  FakeBosch bmp(0x58);
  Rig r;
  r.add(0x76, bmp);
  r.run(200);
  bmp.deadRead = 0xF7;
  TEST_ASSERT_EQUAL_STRING("", r.next().c_str());
  TEST_ASSERT_EQUAL_STRING("", r.air.shown());
  bmp.deadRead = -1;
  TEST_ASSERT_EQUAL_STRING("AIR 25.08 - 1006.53", r.next(31000).c_str());
}

// A chip whose trimming values cannot be read is not used with made-up ones.
static void test_trimming_values_that_cannot_be_read() {
  for (int reg : {0x88, 0xE1}) {
    FakeBosch bme(0x60);
    bme.deadRead = reg;
    Rig r;
    r.add(0x76, bme);
    r.run(25000);
    TEST_ASSERT_EQUAL_MESSAGE(0, r.lines.size(), at("register", reg));
    bme.deadRead = -1;
    TEST_ASSERT_TRUE(r.next(31000) != "");
  }
}

// Either chip gone after every possible transaction: no made-up values, and both are back after it is plugged in.
static void test_a_chip_gone_at_each_step() {
  for (int which = 0; which < 2; which++) {
    for (int life = 0; life <= 14; life++) {
      FakeBosch bme(0x60), bmp(0x58);
      FakeAht aht;
      Rig r;
      r.add(0x76, bmp);
      r.add(0x38, aht);
      FakeChip &gone = which ? static_cast<FakeChip &>(aht) : static_cast<FakeChip &>(bmp);
      gone.life = life;
      r.run(100000);
      TEST_ASSERT_TRUE_MESSAGE(!r.lines.empty(), at(which ? "AHT20 gone after" : "BMP280 gone after", life));
      TEST_ASSERT_EQUAL_STRING_MESSAGE(which ? "AIR 25.08 - 1006.53" : "AIR 25.00 50.0 -", r.lines.back().c_str(),
                                       at("with one chip", life));
      gone.life = -1;
      r.run(45000);
      TEST_ASSERT_EQUAL_STRING_MESSAGE("AIR 25.08 50.0 1006.53", r.lines.back().c_str(), at("back", life));
    }
  }
}

// One chip of the pair comes and goes: the other is read in every cycle and its reading stays on the screen.
static void test_one_silent_chip_does_not_stop_the_other() {
  for (int which = 0; which < 2; which++) {
    FakeBosch bmp(0x58);
    FakeAht aht;
    FakeChip &flaky = which ? static_cast<FakeChip &>(aht) : static_cast<FakeChip &>(bmp);
    const char *alone = which ? "AIR 25.08 - 1006.53" : "AIR 25.00 50.0 -";  // what the other one gives
    Rig r;
    r.add(0x76, bmp);
    r.add(0x38, aht);
    r.run(200);
    for (int i = 0; i < 40; i++) {  // off and on every 7 s: gone at a trigger in some cycles, at a read in others
      flaky.present = i % 2;
      for (int ms = 0; ms < 7000; ms += 10) {
        r.run(10);
        TEST_ASSERT_TRUE_MESSAGE(r.air.shown()[0] != 0, at("the screen line was cleared", which));
      }
    }
    TEST_ASSERT_TRUE_MESSAGE(r.lines.size() >= 27, at("lines missing", which));
    for (size_t i = 1; i < r.times.size(); i++)
      TEST_ASSERT_UINT32_WITHIN_MESSAGE(50, 10100, r.times[i] - r.times[i - 1], at("a cycle without a line", which));

    flaky.present = false;
    r.run(45000);
    TEST_ASSERT_EQUAL_STRING(alone, r.lines.back().c_str());
  }
}

// A chip that was dropped is looked for again 30 s later, not at the next reading.
static void test_a_dropped_chip_is_looked_for_after_30_s() {
  for (int which = 0; which < 2; which++) {
    FakeBosch bmp(0x58);
    FakeAht aht;
    FakeChip &gone = which ? static_cast<FakeChip &>(aht) : static_cast<FakeChip &>(bmp);
    const char *alone = which ? "AIR 25.08 - 1006.53" : "AIR 25.00 50.0 -";
    Rig r;
    r.add(0x76, bmp);
    r.add(0x38, aht);
    r.run(45000);  // past the first look's 30 s
    const size_t before = r.lines.size();
    gone.present = false;
    while (r.lines.size() == before) r.run(10);
    if (which) r.run(10100);  // the AHT20 is dropped at the trigger, not at the read that missed it
    gone.present = true;
    const size_t dropped = r.lines.size();
    r.run(19000);
    for (size_t i = dropped; i < r.lines.size(); i++) TEST_ASSERT_EQUAL_STRING(alone, r.lines[i].c_str());
    r.run(22000);
    TEST_ASSERT_EQUAL_STRING("AIR 25.08 50.0 1006.53", r.lines.back().c_str());
  }
}

// Both bytes of the humidity reading count.
static void test_bme280_humidity_low_byte() {
  FakeBosch bme(0x60);
  bme.raw(ADC_T, ADC_P, 0x75FF);
  Rig r;
  r.add(0x76, bme);
  r.run(200);
  TEST_ASSERT_EQUAL_STRING("AIR 25.08 56.2 1006.53", r.lines.at(0).c_str());
}

static void test_across_the_clock_wrap() {
  FakeBosch bmp(0x58);
  FakeAht aht;
  Rig r;
  r.add(0x76, bmp);
  r.add(0x38, aht);
  r.run(200);
  r.walkTo(0xFFFFFFFFu - 25000);
  r.lines.clear();
  r.times.clear();
  r.run(60000);
  TEST_ASSERT_TRUE_MESSAGE(r.bus.t < 100000, "the clock did not wrap");
  TEST_ASSERT_TRUE(r.lines.size() >= 5 && r.lines.size() <= 7);
  for (size_t i = 1; i < r.times.size(); i++) TEST_ASSERT_UINT32_WITHIN(50, 10100, r.times[i] - r.times[i - 1]);

  r.walkTo(0xFFFFFFFFu - 15000);  // lost before the wrap, found after it
  bmp.present = aht.present = false;
  r.run(11000);
  TEST_ASSERT_EQUAL_STRING("", r.air.shown());
  bmp.present = aht.present = true;
  TEST_ASSERT_EQUAL_STRING("AIR 25.08 50.0 1006.53", r.next(31000).c_str());
}

int main() {
  UNITY_BEGIN();
  RUN_TEST(test_bmp280_alone);
  RUN_TEST(test_bme280);
  RUN_TEST(test_bmp280_with_aht20);
  RUN_TEST(test_aht20_alone_and_negative_temperatures);
  RUN_TEST(test_bosch_below_zero);
  RUN_TEST(test_an_aht20_that_is_not_calibrated_is_initialized);
  RUN_TEST(test_broken_trimming_values);
  RUN_TEST(test_another_chip_at_the_address_is_left_alone);
  RUN_TEST(test_a_reading_every_10_s);
  RUN_TEST(test_no_read_before_the_conversion_is_over);
  RUN_TEST(test_damaged_aht20_frames_are_not_shown);
  RUN_TEST(test_nothing_there_is_looked_for_every_30_s);
  RUN_TEST(test_a_chip_that_comes_late);
  RUN_TEST(test_how_often_a_missing_chip_is_looked_for);
  RUN_TEST(test_the_line_is_cleared_when_the_sensor_is_lost);
  RUN_TEST(test_a_failed_data_read_loses_the_sensor);
  RUN_TEST(test_trimming_values_that_cannot_be_read);
  RUN_TEST(test_a_chip_gone_at_each_step);
  RUN_TEST(test_one_silent_chip_does_not_stop_the_other);
  RUN_TEST(test_a_dropped_chip_is_looked_for_after_30_s);
  RUN_TEST(test_bme280_humidity_low_byte);
  RUN_TEST(test_across_the_clock_wrap);
  return UNITY_END();
}
