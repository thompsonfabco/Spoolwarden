// Spoolwarden reader — ESP32-C3 NFC tag reader for any printer, any slot layout.
// Modular entrypoint: setup(), declarative handleAction() dispatch, and loop().
#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <esp_ota_ops.h>

#include "fw_build.h"  // generated per build by fw_build.py; included only here
#include "buzzer.h"
#include "encoder.h"
#include "hub_client.h"
#include "nfc_uid.h"
#include "nvs_store.h"
#include "oled_ui.h"
#include "ota_updater.h"
#include "reader_config.h"
#include "reader_state.h"

using namespace reader;

const int64_t FW_BUILD_NUM = (int64_t)FW_BUILD;
static ReaderState g_state;
RTC_DATA_ATTR bool hasConnectedOnce = false;  // cold boot beeps on first connect; reconnects stay quiet

namespace {

void i2cScan() {
  Serial.print("I2C scan:");
  int n = 0;
  for (uint8_t a = 1; a < 127; a++) {
    Wire.beginTransmission(a);
    if (Wire.endTransmission() == 0) { Serial.printf(" 0x%02X", a); n++; }
  }
  Serial.println(n ? "" : " nothing answered");
}

void initI2cAndPeripherals(ReaderState& st) {
  // Idle I2C lines must read HIGH (pulled up). LOW with no internal pull-up means
  // no pull-up resistors; LOW even with the pull-up means something holds it down.
  pinMode(PIN_SDA, INPUT); pinMode(PIN_SCL, INPUT); delay(5);
  int sdaF = digitalRead(PIN_SDA), sclF = digitalRead(PIN_SCL);
  pinMode(PIN_SDA, INPUT_PULLUP); pinMode(PIN_SCL, INPUT_PULLUP); delay(5);
  Serial.printf("I2C idle: SDA=%d SCL=%d (no pull)  SDA=%d SCL=%d (internal pull-up)\n",
                sdaF, sclF, digitalRead(PIN_SDA), digitalRead(PIN_SCL));
  // A PN532 left mid-transfer by a C3-only reset can hold SCL low; only a power cycle clears it.
  uint32_t w0 = millis();
  while (digitalRead(PIN_SCL) == LOW && millis() - w0 < I2C_SCL_STUCK_WAIT_MS) delay(1);
  if (digitalRead(PIN_SCL) == LOW) {
    Serial.println("I2C SCL stuck LOW (PN532 wedged?) -> unplug USB to power-cycle");
    buzzPlay(st, BuzzPattern::STUCK);
  }
  Wire.begin(PIN_SDA, PIN_SCL);
  i2cScan();

  if (!st.display.begin(SSD1306_SWITCHCAPVCC, OLED_ADDR)) Serial.println("SSD1306 init failed");
  showBootScreen(st);

  st.nfc.begin();
  uint32_t ver = st.nfc.getFirmwareVersion();
  st.nfcOk = (ver != 0);
  if (!ver) Serial.println("PN532 not found");
  else {
    Serial.printf("PN532 found: chip PN5%02X fw %d.%d\n",
                  (ver >> 24) & 0xFF, (ver >> 16) & 0xFF, (ver >> 8) & 0xFF);
    st.nfc.SAMConfig();
  }
}

[[noreturn]] void runUnconfiguredLoop(ReaderState& st) {
  const esp_partition_t* run = esp_ota_get_running_partition();
  esp_ota_img_states_t otaSt;
  if (esp_ota_get_state_partition(run, &otaSt) == ESP_OK && otaSt == ESP_OTA_IMG_PENDING_VERIFY) {
    Serial.println("unconfigured OTA image pending verify -> rolling back");
    showProgress(st, "Firmware update", "unconfigured\nrolling back...", -1);
    buzzPlay(st, BuzzPattern::ERROR);
    delay(1500);
    esp_ota_mark_app_invalid_rollback_and_reboot();
  }
  showUnconfiguredScreen(st);
  Serial.println(helloLine(FW_BUILD_NUM, false, "-", "-").c_str());
  st.lastActivity = millis();
  for (;;) {
    serialPoll(st);
    screenIdle(st);
    if (pollButton(st, millis()) != BTN_NONE && wakeScreen(st)) showUnconfiguredScreen(st);
    delay(10);
  }
}

void handleAction(ReaderState& st, Action a) {
  switch (a) {
    case ACT_SLOT_MOVED:
      buzzPlay(st, BuzzPattern::TICK); st.scrollStep = 0; redraw(st);
      st.settleAt = millis() + SETTLE_MS;  // re-armed by every detent
      break;
    case ACT_CURSOR_MOVED:
      buzzPlay(st, BuzzPattern::TICK); st.scrollStep = 0; redraw(st);
      break;
    case ACT_RESEND:
      buzzPlay(st, BuzzPattern::TICK);
      if (st.lastUid.length() && st.curSlot()) {
        Serial.printf("re-send %s -> %s\n", st.lastUid.c_str(), st.curSlot()->label.c_str());
        sendScan(st, st.lastUid);
      } else redraw(st);
      break;
    case ACT_OPEN_LIST:
    case ACT_OPEN_ACTIONS:
      buzzPlay(st, BuzzPattern::TICK); st.scrollStep = 0; redraw(st);
      break;
    case ACT_CLOSE_LIST:
      st.settleAt = 0; st.scrollStep = 0; redraw(st);
      break;
    case ACT_PICK_PRINTER:
      buzzPlay(st, BuzzPattern::TICK); st.settleAt = 0; st.scrollStep = 0;
      if (st.curPrinter()) savePrinterChoice(st, st.curPrinter()->id);
      showProgress(st, st.curPrinter() ? st.curPrinter()->name.c_str() : "Printer", "loading slots...", -1);
      st.serverOk = fetchSlots(st, st.savedLabel, false);
      st.listsAt = millis();
      redraw(st);
      break;
    case ACT_OTA:
      buzzPlay(st, BuzzPattern::TICK); otaCheck(st);
      break;
    case ACT_NO_PRINTERS:
      showResult(st, "Printers",
                 st.serverOk ? "none on the server" : st.printersOff ? "off on the Hub" : "server unreachable", false);
      buzzPlay(st, BuzzPattern::ERROR);
      break;
    case ACT_ACTION_SP_INFO:
      buzzPlay(st, BuzzPattern::TICK);
      if (st.curSlot()) showResult(st, st.curSlot()->label.c_str(), spoolInfoText(*st.curSlot()).c_str(), false, INFO_HOLD_MS);
      else redraw(st);
      break;
    case ACT_ACTION_UNLOAD:
      buzzPlay(st, BuzzPattern::TICK); sendUnload(st);
      break;
    default:
      break;
  }
}

void handleEncoder(ReaderState& st, uint32_t now, int np, int ns) {
  int16_t d = takeEncoderDetents();
  if (!d) return;
  if (st.g_rcfg.encoderInvert) d = -d;
  if (wakeScreen(st)) { redraw(st); return; }
  st.resultUntil = 0;
  if (st.uiState == UI_ACTIONS) {
    ActionItem items[6];
    int n = buildActionItems(st, items, 6);
    st.uiCursor = ((st.uiCursor + d) % n + n) % n;
    st.uiLastInput = now;
    buzzPlay(st, BuzzPattern::TICK); st.scrollStep = 0; redraw(st);
  } else if (st.uiState == UI_CONFIRM_UNLOAD) {
    st.uiCursor = ((st.uiCursor + d) % 2 + 2) % 2;
    st.uiLastInput = now;
    buzzPlay(st, BuzzPattern::TICK); redraw(st);
  } else {
    handleAction(st, st.menu.rotate(d, np, ns, now));
  }
}

void handleButton(ReaderState& st, uint32_t now, int np) {
  BtnEvent ev = pollButton(st, now);
  if (ev != BTN_NONE) {
    Serial.printf("button: %s\n", ev == BTN_SHORT ? "short" : ev == BTN_CUE ? "1 s" :
                                  ev == BTN_MENU ? "menu" : "ota");
    if (wakeScreen(st)) { redraw(st); st.swallowPress = (ev == BTN_CUE); return; }
    if (st.swallowPress && ev != BTN_CUE) { st.swallowPress = false; return; }
  }
  if (ev == BTN_NONE) return;
  if (ev == BTN_CUE) { if (!st.swallowPress) buzzPlay(st, BuzzPattern::TICK); return; }

  bool hadResult = (st.resultUntil != 0);
  st.resultUntil = 0;
  if (ev == BTN_SHORT) {
    if (hadResult) { buzzPlay(st, BuzzPattern::TICK); redraw(st); return; }
    if (st.uiState == UI_CONFIRM_UNLOAD) {
      bool yes = (st.uiCursor == 1);
      st.uiState = UI_NORMAL; buzzPlay(st, BuzzPattern::TICK);
      if (yes) sendUnload(st); else redraw(st);
    } else if (st.uiState == UI_ACTIONS) {
      ActionItem items[6];
      int n = buildActionItems(st, items, 6);
      ActionItemId chosen = items[(st.uiCursor >= 0 && st.uiCursor < n) ? st.uiCursor : 0].id;
      if (chosen == ACT_ID_UNLOAD) {
        st.uiState = UI_CONFIRM_UNLOAD; st.uiCursor = 0; st.uiLastInput = now;
        buzzPlay(st, BuzzPattern::TICK); redraw(st);
      } else {
        st.uiState = UI_NORMAL;
        switch (chosen) {
          case ACT_ID_INFO:   handleAction(st, ACT_ACTION_SP_INFO); break;
          case ACT_ID_RESEND: handleAction(st, ACT_RESEND); break;
          case ACT_ID_UPDATE: buzzPlay(st, BuzzPattern::TICK); otaCheck(st); break;
          case ACT_ID_STATUS: buzzPlay(st, BuzzPattern::TICK); showStatusScreen(st); break;
          default:            buzzPlay(st, BuzzPattern::TICK); redraw(st); break;
        }
      }
    } else if (st.menu.mode == MODE_SLOTS) {
      st.uiState = UI_ACTIONS; st.uiCursor = 0; st.uiLastInput = now;
      buzzPlay(st, BuzzPattern::TICK); st.scrollStep = 0; redraw(st);
    } else {
      handleAction(st, st.menu.button(ev, np, now));
    }
  } else if (ev == BTN_MENU && st.uiState != UI_NORMAL) {
    st.uiState = UI_NORMAL; buzzPlay(st, BuzzPattern::TICK); redraw(st);
  } else {
    st.uiState = UI_NORMAL; handleAction(st, st.menu.button(ev, np, now));
  }
}

}  // namespace

void setup() {
  Serial.setRxBufferSize(MAX_LINE + 64);
  Serial.begin(115200);
  loadSettings(g_state);
  loadRemoteConfig(g_state);
  initEncoder();
  buzzIdle(g_state);
  initHubUrls(g_state);
  initI2cAndPeripherals(g_state);

  Serial.printf("firmware build %lld\n", (long long)FW_BUILD_NUM);
  if (!g_state.configured) runUnconfiguredLoop(g_state);

  connectWifi(g_state);
  g_state.apiTls.setCACert(g_state.rootCa());
  confirmOtaImage(g_state);
  initSavedSelection(g_state);

  uint32_t reachStart = millis();
  refreshLists(g_state, false, HUB_CHECK_MS);
  while (WiFi.status() == WL_CONNECTED && !g_state.serverOk && millis() - reachStart < SETUP_REACH_WINDOW_MS) {
    serialPoll(g_state);
    delay(HUB_CHECK_RETRY_MS);
    refreshLists(g_state, false, HUB_CHECK_MS);
  }
  checkForUpdate(g_state);
  syncRemoteConfig(g_state);
  g_state.lastActivity = millis();
  redraw(g_state);
  if (WiFi.status() != WL_CONNECTED || !g_state.serverOk) buzzPlay(g_state, BuzzPattern::ERROR);
  else if (!hasConnectedOnce) { hasConnectedOnce = true; buzzPlay(g_state, BuzzPattern::OK); }
  Serial.println(helloLine(FW_BUILD_NUM, true, g_state.boot.wifiText(), g_state.boot.serverText()).c_str());
}

void loop() {
  serialPoll(g_state);
  uint32_t now = millis();
  int np = (int)g_state.printers.size();
  int ns = g_state.slotsUsable() ? (int)g_state.slots().size() : 0;

  handleEncoder(g_state, now, np, ns);
  if (g_state.settleAt && (int32_t)(millis() - g_state.settleAt) >= 0) {
    g_state.settleAt = 0;
    if (g_state.menu.mode == MODE_SLOTS && g_state.curSlot()) saveSlotChoice(g_state, g_state.curSlot()->label);
  }
  handleButton(g_state, now, np);
  if (g_state.uiState != UI_NORMAL && now - g_state.uiLastInput >= LIST_TIMEOUT_MS) {
    g_state.uiState = UI_NORMAL; redraw(g_state);
  }
  if (g_state.menu.tick(millis()) == ACT_CLOSE_LIST) redraw(g_state);
  if (g_state.resultUntil && (int32_t)(millis() - g_state.resultUntil) >= 0) {
    g_state.resultUntil = 0; redraw(g_state);
  }

  if (!g_state.resultUntil && g_state.uiState == UI_NORMAL && g_state.menu.mode == MODE_SLOTS && !g_state.settleAt) {
    uint32_t listRefreshMs = (uint32_t)g_state.g_rcfg.listRefreshS * 1000UL;
    if (listsDue(millis(), g_state.listsAt, g_state.serverOk, g_state.scr != SCR_OFF,
                 listRefreshMs, listRetryMs(g_state.listFails))) {
      static int bgRefreshCount = 0;
      refreshLists(g_state, (++bgRefreshCount % LIST_FULL_EVERY) != 0);
      if (g_state.scr != SCR_OFF) redraw(g_state);
    }
    if (millis() - g_state.updCheckAt > (uint32_t)g_state.g_rcfg.otaCheckHours * 3600000UL) {
      checkForUpdate(g_state);
      if (g_state.scr != SCR_OFF) redraw(g_state);
    }
    if (millis() - g_state.rcfgSyncAt > listRefreshMs) syncRemoteConfig(g_state);
  }
  if (!g_state.resultUntil && g_state.scr != SCR_OFF && millis() - g_state.scrollAt > MARQUEE_STEP_MS) {
    g_state.scrollAt = millis();
    if (needsScroll(g_state)) { g_state.scrollStep++; redraw(g_state); }
  }
  screenIdle(g_state);

  uint8_t uid[7]; uint8_t uidLen = 0;
  if (g_state.nfc.readPassiveTargetID(PN532_MIFARE_ISO14443A, uid, &uidLen, NFC_POLL_TIMEOUT_MS)) {
    String u = formatUid(uid, uidLen);
    if (g_state.tagGate.accept(u.c_str(), millis(), (uint32_t)g_state.g_rcfg.scanCooldownMs)) {
      g_state.lastUid = u;
      wakeScreen(g_state);
      g_state.uiState = UI_NORMAL;
      if (g_state.menu.mode == MODE_PRINTERS || g_state.menu.mode == MODE_ACTIONS) g_state.menu.mode = MODE_SLOTS;
      Serial.printf("tag %s -> %s / %s\n", u.c_str(),
                    g_state.curPrinter() ? g_state.curPrinter()->id.c_str() : "-",
                    g_state.curSlot() ? g_state.curSlot()->label.c_str() : "-");
      sendScan(g_state, u);
    }
  } else {
    g_state.tagGate.noTag();
  }
}
