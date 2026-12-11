// Explicit state container for the Spoolwarden reader, replacing scattered
// file-scope globals.
#pragma once

#include <Arduino.h>
#include <Wire.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <Adafruit_PN532.h>
#include <Adafruit_SSD1306.h>
#include <Preferences.h>

#include <cstdint>
#include <string>
#include <vector>

#include "reader_config.h"
#include "reader_api.h"
#include "menu.h"
#include "settings.h"

enum UiState { UI_NORMAL, UI_ACTIONS, UI_CONFIRM_UNLOAD };
enum Screen  { SCR_ON, SCR_DIM, SCR_OFF };

struct ReaderUrls {
  String printers;
  String scan;
  String unload;
  String healthz;
  String manifest;
  String bin;
  String config;
  String configAck;
};

struct ReaderState {
  // Hardware & network clients
  Adafruit_PN532   nfc{PN532_IRQ, PN532_RESET};
  Adafruit_SSD1306 display{OLED_W, OLED_H, &Wire, -1};
  WiFiClientSecure apiTls;
  HTTPClient       apiHttp;
  Preferences      prefs;

  // Endpoint URLs built from cfg.base at startup
  ReaderUrls urls;

  // Persisted & remote configuration
  reader::Settings     cfg;
  reader::RemoteConfig g_rcfg;
  reader::BootReport   boot;
  bool configured          = false;
  bool printerNew          = false;
  bool pendingCompiledSave = false;

  // Printer / slot lists & menu state
  std::vector<reader::PrinterEntry> printers;
  reader::SlotCache slotCache;
  reader::Menu      menu;
  reader::Button    button;
  bool serverOk = false;
  bool printersOff = false;  // the Hub answered the printer list with 409 (printers and Klipper off): reached, not down
  bool nfcOk    = false;

  // Overlay UI & scan state
  UiState  uiState     = UI_NORMAL;
  int      uiCursor    = 0;
  uint32_t uiLastInput = 0;

  reader::TagGate tagGate;
  String   lastUid;
  uint32_t resultUntil = 0;

  // OLED marquee & power management
  bool     updateReady  = false;
  uint32_t scrollStep   = 0;
  uint32_t scrollAt     = 0;
  Screen   scr          = SCR_ON;
  uint32_t lastActivity = 0;
  bool     swallowPress = false;

  // Hub discovery & background sync state
  bool          mdnsUp    = false;
  volatile bool wifiGotIp = false;
  std::string   hubIpNow;

  std::string savedPrinter;
  std::string savedLabel;

  uint32_t listsAt         = 0;
  int      listFails       = 0;
  uint32_t settleAt        = 0;
  uint32_t updCheckAt      = 0;
  uint32_t rcfgSyncAt      = 0;
  uint32_t otaBackoffUntil = 0;

  // USB serial line buffer (FK? / FK-SET)
  reader::LineReader serialLines;

  std::vector<reader::SlotEntry>& slots() { return slotCache.slots; }
  const std::vector<reader::SlotEntry>& slots() const { return slotCache.slots; }

  const reader::PrinterEntry* curPrinter() const {
    return (menu.printer >= 0 && menu.printer < (int)printers.size())
               ? &printers[menu.printer]
               : nullptr;
  }

  // Only slots fetched for the selected printer count; after a printer change whose
  // fetch failed there are none (the screen says "No slots" and scans are refused).
  bool slotsUsable() const {
    const reader::PrinterEntry* p = curPrinter();
    return p && slotCache.usableFor(p->id);
  }

  const reader::SlotEntry* curSlot() const {
    if (!slotsUsable()) return nullptr;
    const auto& s = slotCache.slots;
    return (menu.slot >= 0 && menu.slot < (int)s.size()) ? &s[menu.slot] : nullptr;
  }

  const char* rootCa() const {
    return cfg.rootCa.empty() ? DEFAULT_ROOT_CA : cfg.rootCa.c_str();
  }
};
