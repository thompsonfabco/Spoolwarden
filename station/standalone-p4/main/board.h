#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

// One lifetime per boot. The caller owns LVGL and runs lv_timer_handler().
esp_err_t board_init(void);
void board_backlight(unsigned percent);
bool board_touch_online(void);
esp_err_t board_amplifier(bool enabled);

// Called on the NFC task. Copy the 4, 7 or 10 UID bytes before returning.
void board_nfc_start(void (*on_uid)(const uint8_t *, size_t));
bool board_nfc_online(void);
bool board_nfc_ambiguous(void);

#ifdef __cplusplus
}
#endif
