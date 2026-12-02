// SSD1306 OLED screens, marquee scrolling, action/confirm overlays, and screen sleep.
#pragma once

#include <Arduino.h>
#include <Adafruit_SSD1306.h>
#include <cstdint>

#include "reader_config.h"
#include "reader_state.h"

enum ActionItemId {
  ACT_ID_INFO,
  ACT_ID_RESEND,
  ACT_ID_UNLOAD,
  ACT_ID_UPDATE,
  ACT_ID_STATUS,
  ACT_ID_BACK,
};

struct ActionItem {
  const char* label;
  ActionItemId id;
};

int  buildActionItems(const ReaderState& st, ActionItem* out, int maxItems);
bool needsScroll(const ReaderState& st);

void oledHeader(Adafruit_SSD1306& display, const String& left, const String& right);
void showPicker(ReaderState& st);
void showPrinterList(ReaderState& st);
void showActionList(ReaderState& st);
void showUnloadConfirm(ReaderState& st);
void redraw(ReaderState& st);

void showResult(ReaderState& st, const char* line1, const char* line2, bool big2,
                uint32_t holdMs = RESULT_HOLD_MS);
void showProgress(ReaderState& st, const char* title, const char* line, int pct);
void showStatusScreen(ReaderState& st);
void showBootScreen(ReaderState& st);
void showUnconfiguredScreen(ReaderState& st);

// Returns true if the screen was off before waking.
bool wakeScreen(ReaderState& st);
void screenIdle(ReaderState& st);
