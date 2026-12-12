// SSD1306 OLED screens, marquee scrolling, action/confirm overlays, and screen sleep.
#include "oled_ui.h"

#include <WiFi.h>
#include <cstdio>
#include <cstring>

#include "menu.h"
#include "reader_api.h"

using namespace reader;

int buildActionItems(const ReaderState& st, ActionItem* out, int maxItems) {
  int n = 0;
  if (n < maxItems) out[n++] = {"Spool info", ACT_ID_INFO};
  if (st.lastUid.length() && n < maxItems) out[n++] = {"Re-send last tag", ACT_ID_RESEND};
  if (unloadOffered(st.curSlot()) && n < maxItems) out[n++] = {"Unload slot", ACT_ID_UNLOAD};
  if (st.updateReady && n < maxItems) out[n++] = {"Update FW", ACT_ID_UPDATE};
  if (n < maxItems) out[n++] = {"Status", ACT_ID_STATUS};
  if (n < maxItems) out[n++] = {"Back", ACT_ID_BACK};
  return n;
}

bool needsScroll(const ReaderState& st) {
  if (st.menu.mode == MODE_PRINTERS) {
    for (const auto& p : st.printers) {
      if (p.name.size() > (size_t)OLED_COLS - 2) return true;
    }
    return false;
  }
  if (st.menu.mode == MODE_ACTIONS) return false;
  const PrinterEntry* p = st.curPrinter();
  const SlotEntry* s = st.curSlot();
  if (p && p->name.size() > (size_t)OLED_COLS - 6) return true;
  if (s) {
    if (s->label.size() > labelColumns(labelTextSize(s->label.size()))) return true;
    if (slotContents(*s).size() > (size_t)OLED_COLS) return true;
  }
  return false;
}

void oledHeader(Adafruit_SSD1306& display, const String& left, const String& right) {
  display.setTextSize(1);
  int maxLeft = right.length() ? max(0, OLED_COLS - (int)right.length() - 1) : OLED_COLS;
  String clipped = left.length() > (unsigned int)maxLeft ? left.substring(0, maxLeft) : left;
  display.setCursor(0, 0);
  display.print(clipped);
  if (right.length()) {
    display.setCursor(OLED_W - 6 * right.length(), 0);
    display.print(right);
  }
  display.drawFastHLine(0, 11, OLED_W, SSD1306_WHITE);
}

void showPicker(ReaderState& st) {
  auto& display = st.display;
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  const PrinterEntry* p = st.curPrinter();
  const SlotEntry* s = st.curSlot();
  if (!p) {
    oledHeader(display, "Spoolwarden reader", !st.nfcOk ? "NFC err" : "");
    display.setTextSize(1);
    display.setCursor(0, 20);
    if (WiFi.status() != WL_CONNECTED) display.print("No WiFi");
    else if (!st.serverOk)             display.print("Server unreachable\nretrying...");
    else                               display.print("No printers set up\non the server");
    if (!st.nfcOk)      { display.setCursor(0, 42); display.print("NFC error"); }
    if (st.updateReady) { display.setCursor(0, 54); display.print("update: hold knob 4s"); }
    display.display();
    return;
  }
  String right;
  if (!st.nfcOk) right = "NFC err";
  else if (WiFi.status() != WL_CONNECTED || !st.serverOk) right = "Offline";
  else if (st.updateReady) right = "UPD";
  else if (s) right = String(st.menu.slot + 1) + "/" + String(st.slots().size());

  size_t nameCols = OLED_COLS - (right.length() ? right.length() + 1 : 0);
  oledHeader(display, marquee(p->name, nameCols, st.scrollStep).c_str(), right);
  if (!s) {
    display.setTextSize(2);
    display.setCursor(0, 20);
    display.print("No slots");
    display.setTextSize(1);
    display.setCursor(0, 54);
    display.print(st.serverOk ? "none reported" : "server unreachable");
    display.display();
    return;
  }
  int ts = labelTextSize(s->label.size());
  display.setTextSize(ts);
  display.setCursor(0, ts == 3 ? 20 : 24);
  display.print(marquee(s->label, labelColumns(ts), st.scrollStep).c_str());
  display.setTextSize(1);
  display.setCursor(0, 54);
  display.print(marquee(slotContents(*s), OLED_COLS, st.scrollStep).c_str());
  display.display();
}

// Printer list: up to 4 rows around the cursor, the cursor row inverted.
void showPrinterList(ReaderState& st) {
  auto& display = st.display;
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  oledHeader(display, "Pick printer",
             String(st.menu.cursor + 1) + "/" + String(st.printers.size()));
  const int rows = 4;
  int first = st.menu.cursor - rows / 2;
  if (first > (int)st.printers.size() - rows) first = (int)st.printers.size() - rows;
  if (first < 0) first = 0;
  for (int r = 0; r < rows && first + r < (int)st.printers.size(); r++) {
    int i = first + r;
    int y = 14 + r * 12;
    bool on = i == st.menu.cursor;
    if (on) display.fillRect(0, y - 1, OLED_W, 11, SSD1306_WHITE);
    display.setTextColor(on ? SSD1306_BLACK : SSD1306_WHITE);
    display.setCursor(2, y + 1);
    std::string name = on ? marquee(st.printers[i].name, OLED_COLS - 1, st.scrollStep)
                          : st.printers[i].name.substr(0, OLED_COLS - 1);
    display.print(name.c_str());
  }
  display.setTextColor(SSD1306_WHITE);
  display.display();
}

void showActionList(ReaderState& st) {
  ActionItem items[6];
  int n = buildActionItems(st, items, 6);
  if (st.uiCursor < 0) st.uiCursor = 0;
  if (st.uiCursor >= n) st.uiCursor = n - 1;
  const SlotEntry* s = st.curSlot();
  auto& display = st.display;
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  String right = String(st.uiCursor + 1) + "/" + String(n);
  size_t titleCols = OLED_COLS - right.length() - 1;
  oledHeader(display, marquee(s ? s->label : "Slot", titleCols, st.scrollStep).c_str(), right);
  const int rows = 4;
  int first = st.uiCursor - rows / 2;
  if (first > n - rows) first = n - rows;
  if (first < 0) first = 0;
  for (int r = 0; r < rows && first + r < n; r++) {
    int i = first + r;
    int y = 14 + r * 12;
    bool on = i == st.uiCursor;
    if (on) display.fillRect(0, y - 1, OLED_W, 11, SSD1306_WHITE);
    display.setTextColor(on ? SSD1306_BLACK : SSD1306_WHITE);
    display.setCursor(2, y + 1);
    display.print(items[i].label);
  }
  display.setTextColor(SSD1306_WHITE);
  display.display();
}

void showUnloadConfirm(ReaderState& st) {
  static const char* const opts[2] = {"No", "Yes"};
  const SlotEntry* s = st.curSlot();
  auto& display = st.display;
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  String title = s ? String("Unload ") + s->label.c_str() : String("Unload slot");
  oledHeader(display, title, "");
  display.setTextSize(1);
  display.setCursor(0, 16);
  display.print("Unload this slot?");
  for (int i = 0; i < 2; i++) {
    int y = 30 + i * 12;
    bool on = i == st.uiCursor;
    if (on) display.fillRect(0, y - 1, OLED_W, 11, SSD1306_WHITE);
    display.setTextColor(on ? SSD1306_BLACK : SSD1306_WHITE);
    display.setCursor(2, y + 1);
    display.print(opts[i]);
  }
  display.setTextColor(SSD1306_WHITE);
  display.display();
}

void redraw(ReaderState& st) {
  if (st.uiState == UI_ACTIONS) showActionList(st);
  else if (st.uiState == UI_CONFIRM_UNLOAD) showUnloadConfirm(st);
  else if (st.menu.mode == MODE_PRINTERS) showPrinterList(st);
  else showPicker(st);
}

void showResult(ReaderState& st, const char* line1, const char* line2, bool big2, uint32_t holdMs) {
  auto& display = st.display;
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  display.setTextSize(1);
  char clipped[OLED_COLS + 1];
  strncpy(clipped, line1, OLED_COLS);
  clipped[OLED_COLS] = '\0';
  display.setCursor(0, 0);
  display.print(clipped);
  display.drawFastHLine(0, 11, OLED_W, SSD1306_WHITE);
  display.setTextSize(big2 ? 2 : 1);
  display.setCursor(0, big2 ? 24 : 16);
  display.print(line2);
  display.display();
  st.resultUntil = millis() + holdMs;
}

void showProgress(ReaderState& st, const char* title, const char* line, int pct) {
  auto& display = st.display;
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  display.setTextSize(1);
  char clipped[OLED_COLS + 1];
  strncpy(clipped, title, OLED_COLS);
  clipped[OLED_COLS] = '\0';
  display.setCursor(0, 0);
  display.print(clipped);
  display.drawFastHLine(0, 11, OLED_W, SSD1306_WHITE);
  display.setCursor(0, 20);
  display.print(line);
  if (pct >= 0) {
    display.drawRect(0, 44, OLED_W, 12, SSD1306_WHITE);
    display.fillRect(2, 46, (OLED_W - 4) * pct / 100, 8, SSD1306_WHITE);
  }
  display.display();
}

void showStatusScreen(ReaderState& st) {
  char buf[160];
  String ip = (WiFi.status() == WL_CONNECTED) ? WiFi.localIP().toString() : String("down");
  String hub = st.cfg.base.empty() ? String("-") : String(st.cfg.base.c_str());
  snprintf(buf, sizeof(buf), "IP: %s\nRSSI: %d dBm  NFC: %s\nHub: %s\nBuild: %lld",
           ip.c_str(),
           (WiFi.status() == WL_CONNECTED) ? WiFi.RSSI() : 0,
           st.nfcOk ? "ok" : "err",
           hub.c_str(),
           (long long)FW_BUILD_NUM);
  showResult(st, "Status", buf, false, INFO_HOLD_MS);
}

void showBootScreen(ReaderState& st) {
  auto& display = st.display;
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  display.setTextSize(1);
  display.setCursor(0, 0);
  display.print("Spoolwarden reader\nconnecting WiFi...");
  display.display();
}

void showUnconfiguredScreen(ReaderState& st) {
  auto& display = st.display;
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  display.setTextSize(1);
  display.setCursor(0, 0);
  display.print("Not set up yet.\nPlug me into the kit\nserver and run:\nreader setup\n(or the setup page)");
  display.display();
}

bool wakeScreen(ReaderState& st) {
  st.lastActivity = millis();
  bool wasOff = st.scr == SCR_OFF;
  if (wasOff) st.display.ssd1306_command(SSD1306_DISPLAYON);
  if (st.scr != SCR_ON) st.display.dim(false);
  st.scr = SCR_ON;
  return wasOff;
}

void screenIdle(ReaderState& st) {
  uint32_t idle = millis() - st.lastActivity;
  uint32_t dimMs = (uint32_t)st.g_rcfg.dimAfterS * 1000UL;
  uint32_t offMs = (uint32_t)st.g_rcfg.offAfterS * 1000UL;
  if (st.scr != SCR_OFF && idle > offMs) {
    st.display.ssd1306_command(SSD1306_DISPLAYOFF);
    st.scr = SCR_OFF;
  } else if (st.scr == SCR_ON && idle > dimMs) {
    st.display.dim(true);
    st.scr = SCR_DIM;
  }
}
