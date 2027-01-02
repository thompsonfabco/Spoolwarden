// AHT20 humidity and temperature sensor (I2C 0x38, often on one board with a BMP280): what its 7-byte measurement says
// (status, 20 bits of humidity, 20 bits of temperature, CRC). No Arduino headers (host tests).
#pragma once
#include <stdint.h>

// The datasheet's CRC-8: polynomial 0x31, initial value 0xFF, most significant bit first.
static inline uint8_t aht20Crc(const uint8_t *data, uint8_t n) {
  uint8_t crc = 0xFF;
  while (n--) {
    crc ^= *data++;
    for (int bit = 0; bit < 8; bit++) {
      bool carry = crc & 0x80;
      crc = (uint8_t)(crc << 1);
      if (carry) crc ^= 0x31;
    }
  }
  return crc;
}

// d: the 7 bytes read after a measurement. False while the chip is busy or when the CRC is wrong (the outputs are then
// left as they were); else relative humidity in tenths of a percent and degrees C * 100.
static inline bool aht20Decode(const uint8_t *d, uint32_t &rhTenths, int32_t &centiC) {
  if ((d[0] & 0x80) || aht20Crc(d, 6) != d[6]) return false;
  uint32_t humidity = (uint32_t)d[1] << 12 | (uint32_t)d[2] << 4 | d[3] >> 4;
  uint32_t temperature = (uint32_t)(d[3] & 0x0F) << 16 | (uint32_t)d[4] << 8 | d[5];
  rhTenths = (uint32_t)(((uint64_t)humidity * 1000 + (1 << 19)) >> 20);          // RH% = raw / 2^20 * 100
  centiC = (int32_t)(((int64_t)temperature * 20000 + (1 << 19)) >> 20) - 5000;  // C = raw / 2^20 * 200 - 50
  return true;
}
