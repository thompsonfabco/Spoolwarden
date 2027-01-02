// Room air: a BME280, or a BMP280 + AHT20 board (temperature and pressure from the BMP280, humidity from the AHT20).
// Finds the chips, takes a forced-mode reading every 10 s, and gives the "AIR" line and the screen's bottom line.
// No Arduino headers (host tests).
#pragma once
#include <stdint.h>
#include "bme280.h"
#include "panel_i2c.h"

namespace panel {

class Air {
 public:
  static const uint32_t READ_MS = 10000;  // between readings: the sensor barely warms itself
  static const uint32_t LOOK_MS = 30000;  // between looks for a chip that is not there
  static const uint32_t CONVERT_MS = 100;  // from the trigger to the read (the BMP280 needs ~10 ms, the AHT20 ~80)

  explicit Air(I2cBus &bus) : bus_(bus) {}

  // One pass. Returns "AIR <C> <RH%|-> <hPa|->" when a reading was just taken (valid until the next call), else null.
  const char *poll(uint32_t now);

  const char *shown() const { return shown_; }        // the screen's bottom line; "" with nothing to show
  uint32_t revision() const { return revision_; }     // changes whenever shown() was written

 private:
  static const uint8_t AHT = 0x38;  // the AHT20's address

  bool readRegs(uint8_t reg, uint8_t *data, size_t n);
  bool writeReg(uint8_t reg, uint8_t value);
  bool findBme();
  bool findAht();
  bool trigger(uint32_t now);
  void lost(bool aht, uint32_t now);
  const char *report(int32_t centiC, bool haveRh, uint32_t rhTenths, uint32_t centiHpa);

  I2cBus &bus_;  // the bus both air chips are on
  Bme280Calib cal_ = {};    // the BME/BMP280's trimming values
  uint8_t bme_ = 0;         // the BME/BMP280's address; 0: none
  bool bmeHumid_ = false;   // it is a BME280: it measures humidity
  bool aht_ = false;        // an AHT20 is there
  bool measuring_ = false;  // a measurement was triggered and is to be read
  uint32_t due_ = 0;        // when the next step is
  uint32_t lookAt_ = 0;     // when a missing chip is looked for again
  char line_[64] = "";      // the "AIR" line
  char shown_[24] = "";     // the screen's bottom line
  uint32_t revision_ = 0;   // counts the writes of shown_
};

}  // namespace panel
