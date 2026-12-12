#pragma once

#include <stdint.h>
#include <stddef.h>
#include "esp_err.h"

esp_err_t ws_usb_start(void);
esp_err_t ws_usb_set_resolution(unsigned height);  // Explicit selection: 1080, 720, 480.
esp_err_t ws_capture(void);                         // Asynchronous, one request at a time.
void ws_capture_cancel(void);
void ws_usb_status(char *buf, size_t cap);

// Called on worker tasks. Copy any required bytes before returning.
void app_scale_report(const uint8_t *data, size_t len);
void app_scale_disconnect(void);
void app_photo(const uint8_t *jpeg, size_t len, unsigned width, unsigned height);
void app_photo_error(const char *reason);
