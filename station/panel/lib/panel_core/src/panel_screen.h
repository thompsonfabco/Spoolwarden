// What the OLED shows and when it is written: the station's rows while a station talks, else the offline or Wi-Fi
// words, with room air on the bottom line. Redraws are limited to 10 a second, and the display is probed so that one
// that was unplugged is set up again. No Arduino headers: src/panel_wire.h draws through U8g2.
#pragma once
#include <stdint.h>
#include "panel_link.h"

namespace panel {

// One picture. The strings are valid during the draw() call.
struct ScreenView {
  const char *title;    // the big line
  const char *body[4];  // rows 1-4; "" is blank
  const char *air;      // the bottom line; "" is none
};

struct Oled {
  virtual ~Oled() {}
  virtual bool answers() = 0;                       // the display acknowledges its address
  virtual void start() = 0;                         // sets it up
  virtual void draw(const ScreenView &view) = 0;    // writes the whole picture
};

class StationScreen {
 public:
  static const uint32_t DRAW_GAP_MS = 100;   // at most 10 redraws a second
  static const uint32_t PROBE_MS = 2000;     // between probes of a display that works
  static const uint32_t ABSENT_MS = 30000;   // between looks for a display that is not there

  explicit StationScreen(Oled &oled) : oled_(oled) {}

  void setRow(int row, const char *text);            // 0: title, 1-4: body
  void setOffline(bool off);                         // false once the station talks
  void setWifi(bool on, const Screen &words);        // on: while offline, show these words of the Wi-Fi link
  bool offline() const { return offline_; }
  // One pass; `air` is the bottom line and `airRevision` changes whenever it was written.
  void poll(uint32_t now, const char *air, uint32_t airRevision);

 private:
  bool present(uint32_t now);
  void draw(const char *air);

  Oled &oled_;  // the display driven
  bool present_ = false;      // the display answered and is set up
  bool dirty_ = true;         // the picture is out of date
  bool offline_ = true;       // no station is talking
  bool seen_ = false;         // a station has talked since boot: until then the title says "Waiting for PC", not
                              // "offline" (it may be about to reflash the panel)
  bool wifi_ = false;         // the Wi-Fi words are to be shown while offline
  Screen words_ = {};         // those words
  char rows_[5][41] = {};     // what the station wrote
  uint32_t lookAt_ = 0;       // when an absent display is looked for
  uint32_t probeAt_ = 0;      // when a present one is probed
  uint32_t drawnAt_ = 0;      // when the last picture was written
  uint32_t airRevision_ = 0;  // the bottom line's revision last seen
};

}  // namespace panel
