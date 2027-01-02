// The byte decoding under the air sensor and the NFC reader: Bosch's compensation, the AHT20's frame, the PN532's
// frames and the once-per-presentation rule. Reference values are the data sheets' own examples.
#include <math.h>
#include <string.h>
#include <unity.h>
#include "aht20.h"
#include "bme280.h"
#include "pn532.h"

void setUp() {}
void tearDown() {}

// Stores a 16-bit calibration value as the chip's registers hold it (low byte first).
static void put16(uint8_t *at, int v) {
  at[0] = (uint8_t)v;
  at[1] = (uint8_t)(v >> 8);
}

// A wrong formula or register order shows and reports a wrong room temperature and pressure.
static void test_bmp280_worked_example() {
  static const int WORDS[] = {27504, 26435, -1000, 36477, -10685, 3024, 2855, 140, -7, 15500, -14600, 6000};
  uint8_t c[26] = {0};
  for (int i = 0; i < 12; i++) put16(c + 2 * i, WORDS[i]);
  Bme280Calib cal;
  cal.load(c, nullptr);
  int32_t tf = cal.tFine(519888);
  TEST_ASSERT_EQUAL_INT32(128422, tf);
  TEST_ASSERT_EQUAL_INT32(2508, Bme280Calib::centiC(tf));
  TEST_ASSERT_UINT32_WITHIN(3, 100653, (cal.pressure(415148, tf) + 128) / 256);
  cal.P1 = 0;  // a broken calibration gives no pressure rather than a division by zero
  TEST_ASSERT_EQUAL_UINT32(0, cal.pressure(415148, tf));
}

// Humidity: the integer formula must agree with Bosch's floating-point one, and stay within 0 to 100 %.
static void test_bme280_humidity() {
  uint8_t c[26] = {0}, h[7];
  c[25] = 75;                       // H1
  put16(h, 362);                    // H2
  h[2] = 0;                         // H3
  h[3] = 313 >> 4;                  // H4 = 313: high eight bits
  h[4] = (uint8_t)((313 & 0x0F) | (50 << 4));  // H4's low four, H5 = 50's low four
  h[5] = 50 >> 4;                   // H5's high eight
  h[6] = 30;                        // H6
  Bme280Calib cal;
  cal.load(c, h);
  TEST_ASSERT_EQUAL_INT16(313, cal.H4);
  TEST_ASSERT_EQUAL_INT16(50, cal.H5);
  const int32_t tf = 128422;
  for (int32_t adc = 24000; adc <= 36000; adc += 2000) {
    double v = tf - 76800.0;
    v = (adc - (313 * 64.0 + 50 / 16384.0 * v)) *
        (362 / 65536.0 * (1.0 + 30 / 67108864.0 * v * (1.0 + 0 / 67108864.0 * v)));
    v *= 1.0 - 75 * v / 524288.0;
    v = v < 0 ? 0 : v > 100 ? 100 : v;
    TEST_ASSERT_UINT32_WITHIN(512, (uint32_t)lround(v * 1024), cal.humidity(adc, tf));
  }
  TEST_ASSERT_EQUAL_UINT32(0, cal.humidity(0, tf));
  TEST_ASSERT_EQUAL_UINT32(100 * 1024, cal.humidity(65535, tf));
}

// Every humidity term counts: H3 not zero, H5 large and negative. Expected: the data sheet's integer formula, to the bit.
static void test_bme280_humidity_every_term() {
  uint8_t c[26] = {0}, h[7];
  c[25] = 75;                                   // H1
  put16(h, 362);                                // H2
  h[2] = 175;                                   // H3
  h[3] = 313 >> 4;                              // H4 = 313: high eight bits
  h[4] = (uint8_t)((313 & 0x0F) | (0x8 << 4));  // H4's low four, H5 = -200 (0xF38): low four
  h[5] = 0xF3;                                  // H5's high eight
  h[6] = 30;                                    // H6
  Bme280Calib cal;
  cal.load(c, h);
  TEST_ASSERT_EQUAL_UINT8(175, cal.H3);
  TEST_ASSERT_EQUAL_INT16(-200, cal.H5);
  static const struct {
    int32_t adc;    // raw humidity
    uint32_t want;  // % * 1024
  } CASES[] = {{24000, 26588}, {26111, 38735}, {28000, 49557}, {30207, 62171},
               {32000, 72375}, {34000, 83728}, {36000, 95043}};
  for (const auto &k : CASES) TEST_ASSERT_EQUAL_UINT32(k.want, cal.humidity(k.adc, 128422));
}

// A busy or damaged AHT20 frame must be thrown away, not shown as a reading.
static void test_aht20_frames() {
  TEST_ASSERT_EQUAL_HEX8(0xF7, aht20Crc((const uint8_t *)"123456789", 9));  // the CRC's published check value
  uint8_t d[7] = {0x1C, 0x80, 0x00, 0x06, 0x00, 0x00, 0};                   // 50 %RH, 25 degrees C
  d[6] = aht20Crc(d, 6);
  uint32_t rh = 0;
  int32_t t = 0;
  TEST_ASSERT_TRUE(aht20Decode(d, rh, t));
  TEST_ASSERT_EQUAL_UINT32(500, rh);
  TEST_ASSERT_EQUAL_INT32(2500, t);
  d[6] ^= 1;
  TEST_ASSERT_FALSE(aht20Decode(d, rh, t));
  d[6] ^= 1;
  d[0] |= 0x80;  // busy
  d[6] = aht20Crc(d, 6);
  TEST_ASSERT_FALSE(aht20Decode(d, rh, t));
}

// A badly built frame is not acknowledged by the chip: no tag is ever read.
static void test_pn532_frames() {
  static const uint8_t VERSION_CMD[] = {0x02};  // GetFirmwareVersion, the user manual's example
  static const uint8_t WANT[] = {0x00, 0x00, 0xFF, 0x02, 0xFE, 0xD4, 0x02, 0x2A, 0x00};
  uint8_t out[16];
  TEST_ASSERT_EQUAL(sizeof WANT, pn532Frame(out, VERSION_CMD, 1));
  TEST_ASSERT_EQUAL_MEMORY(WANT, out, sizeof WANT);
  uint8_t ack[7] = {0x01, 0x00, 0x00, 0xFF, 0x00, 0xFF, 0x00};
  TEST_ASSERT_TRUE(pn532IsAck(ack));
  ack[0] = 0;  // not ready
  TEST_ASSERT_FALSE(pn532IsAck(ack));
  ack[0] = 1;
  ack[4] = 0xFF;  // a NACK
  TEST_ASSERT_FALSE(pn532IsAck(ack));
}

// The status byte, then the user manual's GetFirmwareVersion answer.
static const uint8_t ANSWER[] = {0x01, 0x00, 0x00, 0xFF, 0x06, 0xFA, 0xD5, 0x03, 0x32, 0x01, 0x06, 0x07, 0xE8, 0x00};

// Noise on the bus read as an answer would report a tag that is not there.
static void test_pn532_answers() {
  uint8_t n = 0;
  const uint8_t *d = pn532Answer(ANSWER, sizeof ANSWER - 1, 0x03, n);
  TEST_ASSERT_NOT_NULL(d);
  TEST_ASSERT_EQUAL(4, n);
  TEST_ASSERT_EQUAL_MEMORY(ANSWER + 8, d, 4);
  TEST_ASSERT_NULL(pn532Answer(ANSWER, sizeof ANSWER - 1, 0x15, n));  // another command's answer
  // not ready, preamble, start, length checksum, direction, data, data checksum
  static const int BROKEN[] = {0, 1, 3, 5, 6, 9, 12};
  for (int i : BROKEN) {
    uint8_t bad[sizeof ANSWER];
    memcpy(bad, ANSWER, sizeof bad);
    bad[i] ^= 1;
    TEST_ASSERT_NULL(pn532Answer(bad, sizeof bad - 1, 0x03, n));
  }
  TEST_ASSERT_NULL(pn532Answer(ANSWER, 8, 0x03, n));  // too little read
  // a frame longer than what was read (a card's long ATS): refused, or clipped when asked to
  TEST_ASSERT_NULL(pn532Answer(ANSWER, 10, 0x03, n));
  bool clipped = false;
  TEST_ASSERT_NOT_NULL(pn532Answer(ANSWER, 10, 0x03, n, &clipped));
  TEST_ASSERT_TRUE(clipped);
  TEST_ASSERT_EQUAL(3, n);
  TEST_ASSERT_NOT_NULL(pn532Answer(ANSWER, sizeof ANSWER - 1, 0x03, n, &clipped));
  TEST_ASSERT_FALSE(clipped);
}

// A wrong id names the wrong spool. Four and seven byte ids are both in use.
static void test_pn532_tag_id() {
  uint8_t data[17] = {1, 1, 0x00, 0x44, 0x00, 7, 0x04, 0xA1, 0xB2, 0xC3, 0xD4, 0xE5, 0xF6};
  uint8_t uid[10], len = 0;
  TEST_ASSERT_TRUE(pn532Uid(data, 13, uid, len));
  TEST_ASSERT_EQUAL(7, len);
  char hex[21];
  pn532Hex(uid, len, hex);
  TEST_ASSERT_EQUAL_STRING("04a1b2c3d4e5f6", hex);
  TEST_ASSERT_FALSE(pn532Uid(data, 12, uid, len));  // cut short
  data[5] = 4;
  TEST_ASSERT_TRUE(pn532Uid(data, 10, uid, len));
  TEST_ASSERT_EQUAL(4, len);
  data[5] = 10;
  TEST_ASSERT_TRUE(pn532Uid(data, 16, uid, len));
  data[5] = 11;
  TEST_ASSERT_FALSE(pn532Uid(data, 17, uid, len));
  data[5] = 0;
  TEST_ASSERT_FALSE(pn532Uid(data, 13, uid, len));
  data[5] = 4;
  data[0] = 0;  // no target
  TEST_ASSERT_FALSE(pn532Uid(data, 13, uid, len));
}

// A tag resting on the reader is reported once; taken away for a second and put back, again.
static void test_tag_reported_once_per_presentation() {
  static const uint8_t A[] = {1, 2, 3, 4}, B[] = {1, 2, 3, 5}, LONGER[] = {1, 2, 3, 4, 5, 6, 7};
  static const uint32_t FROM[] = {5000, 0xFFFFFF00u};
  for (uint32_t t : FROM) {
    TagGate g;
    TEST_ASSERT_TRUE(g.report(A, 4, t));
    TEST_ASSERT_FALSE(g.report(A, 4, t + 100));
    TEST_ASSERT_FALSE(g.report(A, 4, t + 1099));  // 999 ms after it was last seen
    TEST_ASSERT_TRUE(g.report(A, 4, t + 2099));   // 1000 ms
    TEST_ASSERT_TRUE(g.report(B, 4, t + 2100));
    TEST_ASSERT_TRUE(g.report(A, 4, t + 2101));
    TEST_ASSERT_TRUE(g.report(LONGER, 7, t + 2102));
    TEST_ASSERT_TRUE(g.report(A, 4, t + 2103));
  }
}

int main() {
  UNITY_BEGIN();
  RUN_TEST(test_bmp280_worked_example);
  RUN_TEST(test_bme280_humidity);
  RUN_TEST(test_bme280_humidity_every_term);
  RUN_TEST(test_aht20_frames);
  RUN_TEST(test_pn532_frames);
  RUN_TEST(test_pn532_answers);
  RUN_TEST(test_pn532_tag_id);
  RUN_TEST(test_tag_reported_once_per_presentation);
  return UNITY_END();
}
