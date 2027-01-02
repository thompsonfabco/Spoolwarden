// The panel's I2C parts on the real hardware: panel::I2cBus over Wire, and panel::Oled over U8g2.
//
// OLED: SSD1306 128x64. U8g2 (BSD-2-Clause) with two fonts only: u8g2_font_helvB10_tf (title; Adobe/DEC X11
// HELVB10.BDF, permissive, its notice is in ../PANEL.md) and u8g2_font_6x10_tf (body + air line; X11 Misc-Fixed, public
// domain).
#pragma once
#include <Arduino.h>
#include <Wire.h>
#include <U8g2lib.h>
#include "panel_i2c.h"
#include "panel_screen.h"

namespace panelnet {

struct WireBus : panel::I2cBus {
  bool write(uint8_t addr, const uint8_t *data, size_t n, bool stop = true) override {
    Wire.beginTransmission(addr);
    if (n) Wire.write(data, n);
    return Wire.endTransmission(stop) == 0;
  }
  bool read(uint8_t addr, uint8_t *data, size_t n) override {
    if (Wire.requestFrom(addr, (uint8_t)n) != n) return false;
    for (size_t i = 0; i < n; i++) data[i] = Wire.read();
    return true;
  }
  uint32_t now() override { return millis(); }
  void wait(uint32_t ms) override { delay(ms); }
};

class WireOled : public panel::Oled {
 public:
  WireOled(panel::I2cBus &bus, uint8_t scl, uint8_t sda) : bus_(bus), u8g2_(U8G2_R0, U8X8_PIN_NONE, scl, sda) {}

  void setBusClock(uint32_t hz) { u8g2_.setBusClock(hz); }
  bool answers() override { return bus_.write(ADDR, nullptr, 0); }
  void start() override { u8g2_.begin(); }
  void draw(const panel::ScreenView &view) override {
    u8g2_.clearBuffer();
    u8g2_.setFont(u8g2_font_helvB10_tf);
    if (u8g2_.getStrWidth(view.title) > 128) u8g2_.setFont(u8g2_font_6x10_tf);  // a long title: the small font
    u8g2_.drawStr(0, 11, view.title);
    u8g2_.setFont(u8g2_font_6x10_tf);
    for (int r = 0; r < 4; r++) u8g2_.drawStr(0, 22 + r * 10, view.body[r]);
    if (view.air[0]) {
      u8g2_.drawHLine(0, 53, 128);
      u8g2_.drawStr(0, 63, view.air);
    }
    u8g2_.sendBuffer();
  }

 private:
  static const uint8_t ADDR = 0x3C;  // the display's I2C address

  panel::I2cBus &bus_;                        // for the probe
  U8G2_SSD1306_128X64_NONAME_F_HW_I2C u8g2_;  // the driver and its frame buffer
};

}  // namespace panelnet
