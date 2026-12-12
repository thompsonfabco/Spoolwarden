#pragma once
#include "station.h"
// Caller owns the returned RGB565 thumbnail.
uint16_t *thumbnail(const uint8_t *src, size_t n, unsigned w, unsigned h);
