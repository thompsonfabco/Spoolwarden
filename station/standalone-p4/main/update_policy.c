#include "update_policy.h"
#include "net_policy.h"

#include <string.h>

static bool decimal(const char **p, uint32_t limit, uint32_t *out)
{
    const char *start = *p;
    uint32_t number = 0;
    while (**p >= '0' && **p <= '9') {
        const unsigned digit = *(*p)++ - '0';
        if (number > (limit - digit) / 10) return false;
        number = number * 10 + digit;
    }
    if (*p == start || (*p > start + 1 && *start == '0')) return false;
    *out = number;
    return true;
}

// Accept canonical X.Y.Z and X.Y.Z-dev only. A prerelease sorts first.
static bool version(const char *p, uint64_t *out)
{
    uint64_t v = 0;
    for (unsigned i = 0; i < 3; i++) {
        uint32_t n = 0;
        if (!decimal(&p, 65535, &n)) return false;
        v = (v << 16) | n;
        if (i < 2 && *p++ != '.') return false;
    }
    if (*p && strcmp(p, "-dev")) return false;
    *out = (v << 1) | (*p == '\0');
    return true;
}

bool ota_validate(const char *text, const char *profile, const char *running,
                  const char *hub, const char *radio, ota_offer_t *offer)
{
    if (!text || !profile || !running || !hub || !radio || !offer ||
        strlen(text) > OTA_MANIFEST_MAX) return false;
    size_t prefix = strlen(profile);
    if (strncmp(text, profile, prefix) || text[prefix] != '|') return false;
    char fields[OTA_MANIFEST_MAX + 1];
    strcpy(fields, text + prefix + 1);
    char *v = fields, *required = strchr(v, '|');
    if (!required) return false;
    *required++ = '\0';
    char *compatible = strchr(required, '|');
    if (!compatible) return false;
    *compatible++ = '\0';
    char *length = strchr(compatible, '|');
    if (!length) return false;
    *length++ = '\0';
    uint64_t next, old, minimum, actual, c6;
    if (!version(v, &next) || !version(running, &old) || next <= old ||
        !version(required, &minimum) || !version(hub, &actual) || actual < minimum ||
        !version(compatible, &c6) || strcmp(compatible, radio)) return false;
    const char *p = length;
    uint32_t size;
    if (!decimal(&p, OTA_MAX_BYTES, &size) || size < 288 || *p++ != '|' ||
        !net_hex64(p)) return false;
    offer->size = size;
    strcpy(offer->version, v);  // Canonical version is at most 21 bytes.
    strcpy(offer->sha256, p);
    return true;
}
