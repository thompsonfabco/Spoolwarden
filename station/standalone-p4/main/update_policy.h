#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define OTA_MAX_BYTES (4u * 1024u * 1024u)
#define OTA_PROJECT "spoolwarden_cp5"
#define OTA_MANIFEST_MAX 320

typedef struct {
    char version[32], sha256[65];
    size_t size;
} ota_offer_t;

// Parse only verified signed text. The caller provides the exact acceptable
// image profile, the running project version, and observed peer versions.
bool ota_validate(const char *text, const char *profile, const char *running,
                  const char *hub, const char *radio, ota_offer_t *offer);
