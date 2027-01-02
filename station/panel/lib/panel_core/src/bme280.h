// BME280 / BMP280 compensation: Bosch's integer formulas (datasheet 4.2.3 and 8.2). No Arduino headers, so the host
// tests can check them against the datasheet's worked example.
#pragma once
#include <stdint.h>

// The chip's trimming values, named as in the datasheet.
struct Bme280Calib {
  uint16_t T1;  // temperature
  uint16_t P1;  // pressure
  int16_t T2;   // temperature
  int16_t T3;   // temperature
  int16_t P2;   // pressure, P2 to P9
  int16_t P3;   // pressure
  int16_t P4;   // pressure
  int16_t P5;   // pressure
  int16_t P6;   // pressure
  int16_t P7;   // pressure
  int16_t P8;   // pressure
  int16_t P9;   // pressure
  uint8_t H1;   // humidity (BME280 only), H1 to H6
  uint8_t H3;   // humidity
  int16_t H2;   // humidity
  int16_t H4;   // humidity, 12 bits signed
  int16_t H5;   // humidity, 12 bits signed
  int8_t H6;    // humidity

  // c: registers 0x88-0xA1 (26 bytes); h: registers 0xE1-0xE7 (7 bytes), or null on a BMP280.
  void load(const uint8_t *c, const uint8_t *h) {
    auto word = [c](int at) { return (uint16_t)(c[at] | c[at + 1] << 8); };  // little-endian
    T1 = word(0);
    T2 = (int16_t)word(2);
    T3 = (int16_t)word(4);
    P1 = word(6);
    P2 = (int16_t)word(8);
    P3 = (int16_t)word(10);
    P4 = (int16_t)word(12);
    P5 = (int16_t)word(14);
    P6 = (int16_t)word(16);
    P7 = (int16_t)word(18);
    P8 = (int16_t)word(20);
    P9 = (int16_t)word(22);
    H1 = c[25];
    if (!h) return;
    H2 = (int16_t)(h[0] | h[1] << 8);
    H3 = h[2];
    H4 = (int16_t)((int8_t)h[3] * 16 | (h[4] & 0x0F));  // 0xE4 holds the high bits, 0xE5 is shared with H5
    H5 = (int16_t)((int8_t)h[5] * 16 | h[4] >> 4);
    H6 = (int8_t)h[6];
  }

  // The fine temperature the other two formulas take.
  int32_t tFine(int32_t adcT) const {
    int32_t var1 = (((adcT >> 3) - ((int32_t)T1 << 1)) * T2) >> 11;
    int32_t delta = (adcT >> 4) - (int32_t)T1;
    int32_t var2 = (((delta * delta) >> 12) * T3) >> 14;
    return var1 + var2;
  }

  static int32_t centiC(int32_t tf) { return (tf * 5 + 128) >> 8; }

  // Pa * 256; 0 when the trimming values are broken.
  uint32_t pressure(int32_t adcP, int32_t tf) const {
    int64_t var1 = (int64_t)tf - 128000;
    int64_t var2 = var1 * var1 * P6;
    var2 += (var1 * P5) * ((int64_t)1 << 17);  // times, not shifts: these can be negative
    var2 += (int64_t)P4 * ((int64_t)1 << 35);
    var1 = ((var1 * var1 * P3) >> 8) + ((var1 * P2) * 4096);
    var1 = (((int64_t)1 << 47) + var1) * P1 >> 33;
    if (var1 == 0) return 0;
    int64_t p = 1048576 - adcP;
    p = (((p << 31) - var2) * 3125) / var1;
    var1 = ((int64_t)P9 * (p >> 13) * (p >> 13)) >> 25;
    var2 = ((int64_t)P8 * p) >> 19;
    return (uint32_t)(((p + var1 + var2) >> 8) + ((int64_t)P7 * 16));
  }

  // Relative humidity % * 1024, held to 0 ... 100 %.
  uint32_t humidity(int32_t adcH, int32_t tf) const {
    int32_t v = tf - 76800;
    v = (((((adcH << 14) - ((int32_t)H4 * 1048576) - ((int32_t)H5 * v)) + 16384) >> 15) *
         (((((((v * (int32_t)H6) >> 10) * (((v * (int32_t)H3) >> 11) + 32768)) >> 10) + 2097152) *
           (int32_t)H2 + 8192) >> 14));
    v -= ((((v >> 15) * (v >> 15)) >> 7) * (int32_t)H1) >> 4;
    if (v < 0) v = 0;
    if (v > 419430400) v = 419430400;
    return (uint32_t)(v >> 12);
  }
};
