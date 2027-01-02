#include "panel_screen.h"
#include <string.h>

namespace panel {

void StationScreen::setRow(int row, const char *text) {
  if (row < 0 || row > 4) return;
  const size_t max = sizeof rows_[row] - 1;  // a longer text is cut to the row
  if (strncmp(rows_[row], text, max) == 0) return;
  strncpy(rows_[row], text, max);
  rows_[row][max] = 0;
  dirty_ = true;
}

void StationScreen::setOffline(bool off) {
  if (!off) seen_ = true;
  if (off == offline_) return;
  offline_ = off;
  dirty_ = true;
}

void StationScreen::setWifi(bool on, const Screen &words) {
  if (on == wifi_ && (!on || memcmp(&words, &words_, sizeof words_) == 0)) return;
  wifi_ = on;
  if (on) words_ = words;
  if (offline_) dirty_ = true;
}

// A probe. A display that does not answer is set up again, as at boot, once it does.
bool StationScreen::present(uint32_t now) {
  probeAt_ = now + PROBE_MS;
  if (oled_.answers()) return true;
  present_ = false;
  lookAt_ = now + PROBE_MS;
  return false;
}

void StationScreen::poll(uint32_t now, const char *air, uint32_t airRevision) {
  if (!present_) {
    if ((int32_t)(now - lookAt_) < 0) return;
    lookAt_ = now + ABSENT_MS;
    if (!oled_.answers()) return;
    oled_.start();
    present_ = dirty_ = true;
    probeAt_ = now + PROBE_MS;
  }
  if (airRevision != airRevision_) {
    airRevision_ = airRevision;
    dirty_ = true;
  }
  if (!dirty_) {
    if ((int32_t)(now - probeAt_) >= 0) present(now);
    return;
  }
  if (now - drawnAt_ < DRAW_GAP_MS || !present(now)) return;
  dirty_ = false;
  drawnAt_ = now;
  draw(air);
}

void StationScreen::draw(const char *air) {
  ScreenView view = {"", {"", "", "", ""}, air};
  if (!offline_) {
    view.title = rows_[0];
    for (int r = 0; r < 4; r++) view.body[r] = rows_[r + 1];
  } else if (wifi_) {
    view.title = words_.rows[0];
    for (int r = 0; r < 4; r++) view.body[r] = words_.rows[r + 1];
  } else if (seen_) {
    view.title = "Station offline";
    view.body[0] = "Check PC / USB cable";
  } else {
    view.title = "Waiting for PC";
  }
  oled_.draw(view);
}

}  // namespace panel
