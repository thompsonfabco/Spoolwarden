#pragma once

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

#define WS_JPEG_MAX (3u * 1024u * 1024u)
#define WS_CAPTURE_MS 5000
#define WS_SETTLE_MS 450
#define WS_MAX_INTERVAL 20000000u // 100 ns units. Leave room for two frames in 5 s.

unsigned ws_mode_width(unsigned height);
uint32_t ws_discrete_interval(const uint32_t *intervals, size_t count);
uint32_t ws_range_interval(uint32_t min, uint32_t max, uint32_t step);
bool ws_is_scale_descriptor(const uint8_t *data, size_t len);
bool ws_jpeg_matches(const uint8_t *data, size_t len, unsigned width, unsigned height);
bool ws_payload_fits(size_t size, uint32_t interval, uint32_t bytes_per_sec);
