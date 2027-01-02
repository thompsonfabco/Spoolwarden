#include "panel_air.h"
#include <stdio.h>
#include <string.h>
#include "aht20.h"

namespace panel {

bool Air::readRegs(uint8_t reg, uint8_t *data, size_t n) {
  return bus_.write(bme_, &reg, 1, false) && bus_.read(bme_, data, n);
}

bool Air::writeReg(uint8_t reg, uint8_t value) {
  const uint8_t out[2] = {reg, value};
  return bus_.write(bme_, out, sizeof out);
}

// A BME280 (id 0x60) or BMP280 (id 0x58) at either of its addresses, with its trimming values read and set up.
bool Air::findBme() {
  for (uint8_t addr = 0x76; addr <= 0x77; addr++) {
    bme_ = addr;
    uint8_t id;
    if (!readRegs(0xD0, &id, 1) || (id != 0x60 && id != 0x58)) continue;
    bmeHumid_ = id == 0x60;
    uint8_t tp[26], h[7];
    if (!readRegs(0x88, tp, sizeof tp) || (bmeHumid_ && !readRegs(0xE1, h, sizeof h))) continue;
    cal_.load(tp, bmeHumid_ ? h : nullptr);
    if (bmeHumid_) writeReg(0xF2, 0x01);  // humidity x1 (takes effect with the next ctrl_meas write)
    writeReg(0xF5, 0x00);                 // no IIR filter (forced mode)
    return true;
  }
  bme_ = 0;
  return false;
}

bool Air::findAht() {
  uint8_t status;
  if (!bus_.write(AHT, nullptr, 0) || !bus_.read(AHT, &status, 1)) return false;
  if (status & 0x08) return true;  // calibrated
  static const uint8_t INIT[3] = {0xBE, 0x08, 0x00};  // the initialization command
  if (!bus_.write(AHT, INIT, sizeof INIT)) return false;
  bus_.wait(10);
  return true;
}

// Starts a measurement on every chip there is; false when none is left.
bool Air::trigger(uint32_t now) {
  static const uint8_t MEASURE[3] = {0xAC, 0x33, 0x00};     // the AHT20's trigger command
  if (bme_ && !writeReg(0xF4, 0x25)) lost(false, now);      // temperature x1, pressure x1, forced
  if (aht_ && !bus_.write(AHT, MEASURE, sizeof MEASURE)) lost(true, now);
  return bme_ || aht_;
}

// A chip stopped answering: it is dropped and looked for again later. With none left, nothing happens until then and
// the old reading leaves the screen.
void Air::lost(bool aht, uint32_t now) {
  if (aht) aht_ = false;
  else bme_ = 0;
  lookAt_ = now + LOOK_MS;
  if (bme_ || aht_) return;
  due_ = now + LOOK_MS;
  if (shown_[0]) {
    shown_[0] = 0;
    revision_++;
  }
}

const char *Air::poll(uint32_t now) {
  if ((int32_t)(now - due_) < 0) return nullptr;
  if (!measuring_) {
    bool none = !bme_ && !aht_;
    if (none || ((!bme_ || !aht_) && (int32_t)(now - lookAt_) >= 0)) {
      lookAt_ = now + LOOK_MS;
      if (!bme_) findBme();
      if (!aht_) aht_ = findAht();
      if (!bme_ && !aht_) {
        due_ = now + LOOK_MS;
        return nullptr;
      }
    }
    if (!trigger(now)) return nullptr;
    measuring_ = true;
    due_ = now + CONVERT_MS;
    return nullptr;
  }

  measuring_ = false;
  due_ = now + READ_MS;
  int32_t centiC = 0;
  uint32_t centiHpa = 0, rhTenths = 0;  // 0 hPa: no pressure
  bool haveT = false, haveRh = false;
  uint8_t d[8];  // pressure, temperature and, on a BME280, humidity
  if (bme_ && !readRegs(0xF7, d, bmeHumid_ ? 8 : 6)) lost(false, now);
  if (bme_) {
    int32_t adcP = (int32_t)d[0] << 12 | d[1] << 4 | d[2] >> 4;
    int32_t adcT = (int32_t)d[3] << 12 | d[4] << 4 | d[5] >> 4;
    int32_t fine = cal_.tFine(adcT);
    uint32_t pa256 = cal_.pressure(adcP, fine);
    if (pa256) {  // broken trimming values: neither temperature nor pressure
      centiC = Bme280Calib::centiC(fine);
      centiHpa = (pa256 + 128) / 256;  // a Pa is a hundredth of a hPa
      haveT = true;
    }
    if (bmeHumid_) {
      rhTenths = (cal_.humidity(d[6] << 8 | d[7], fine) * 10 + 512) / 1024;
      haveRh = true;
    }
  }
  if (aht_) {
    uint8_t d[7];
    int32_t ahtC;
    if (bus_.read(AHT, d, sizeof d) && aht20Decode(d, rhTenths, ahtC)) {
      haveRh = true;
      if (!haveT) {  // the AHT20's temperature only without a BMP280's
        centiC = ahtC;
        haveT = true;
      }
    }
  }
  return haveT ? report(centiC, haveRh, rhTenths, centiHpa) : nullptr;
}

// Writes the station's line and the screen's ("22.7°C 61%RH 1017hPa": 21 characters of the 6x10 font).
const char *Air::report(int32_t centiC, bool haveRh, uint32_t rhTenths, uint32_t centiHpa) {
  char rh[16] = "-", hpa[24] = "-";
  if (haveRh) snprintf(rh, sizeof rh, "%u.%u", (unsigned)(rhTenths / 10), (unsigned)(rhTenths % 10));
  if (centiHpa) snprintf(hpa, sizeof hpa, "%u.%02u", (unsigned)(centiHpa / 100), (unsigned)(centiHpa % 100));
  int hundredths = (int)(centiC < 0 ? -centiC : centiC);
  snprintf(line_, sizeof line_, "AIR %s%d.%02d %s %s", centiC < 0 ? "-" : "", hundredths / 100, hundredths % 100, rh,
           hpa);

  int tenths = (int)((centiC + (centiC < 0 ? -5 : 5)) / 10);  // rounded away from zero
  int size = tenths < 0 ? -tenths : tenths;
  char t[24], h[20] = "", p[24] = "";
  snprintf(t, sizeof t, "%s%d.%d\xb0" "C", tenths < 0 ? "-" : "", size / 10, size % 10);
  if (haveRh) snprintf(h, sizeof h, " %u%%RH", (unsigned)((rhTenths + 5) / 10));
  if (centiHpa) snprintf(p, sizeof p, " %uhPa", (unsigned)((centiHpa + 50) / 100));
  char all[sizeof t + sizeof h + sizeof p];
  snprintf(all, sizeof all, "%s%s%s", t, h, p);
  size_t n = strnlen(all, sizeof shown_ - 1);
  memcpy(shown_, all, n);
  shown_[n] = 0;
  revision_++;
  return line_;
}

}  // namespace panel
