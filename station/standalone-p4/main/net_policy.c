// Spoolwarden station_requests.py v2. No time, radio or controller state needed.
#include "net_policy.h"
#include <stdio.h>
#include <string.h>
#ifdef ESP_PLATFORM
#include "psa/crypto.h"
#else
#include <openssl/sha.h>
#endif

void net_erase(void *p, size_t n)
{
    volatile uint8_t *v = p;
    while (n--) *v++ = 0;
}

static bool alnum_ascii(char c)
{
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9');
}

bool net_parse_origin(const char *url, net_origin_t *out)
{
    if (!url || !out) return false;
    if (!strncmp(url, "https://", 8)) url += 8;
    size_t n = strcspn(url, ":/");
    if (!n || n >= sizeof(out->host) || !alnum_ascii(url[0]) || !alnum_ascii(url[n - 1])) return false;
    for (size_t i = 1; i < n; i++) {
        if (!alnum_ascii(url[i]) && url[i] != '-' && url[i] != '.') return false;
        if (url[i] == '.' && url[i-1] == '.') return false;
    }
    const char *end = url + n;
    unsigned port = 443;
    if (*end == ':') {
        ++end;
        port = 0;
        while (*end >= '0' && *end <= '9') {
            port = 10 * port + (unsigned)(*end++ - '0');
            if (port > 65535) return false;
        }
        if (!port) return false;
    }
    if (*end && strcmp(end, "/")) return false;
    memcpy(out->host, url, n);
    out->host[n] = 0;
    out->port = (uint16_t)port;
    return true;
}

bool net_path_ok(const char *path)
{
    static const char root[] = "/api/station/";
    if (!path || strncmp(path, root, sizeof(root)-1) || !path[sizeof(root)-1] ||
        strlen(path) > 512 || strstr(path, "..") || strstr(path, "//")) return false;
    for (; *path; path++) {
        if (!alnum_ascii(*path) && !strchr("/-_.?&=:", *path)) return false;
    }
    return true;
}

bool net_token_ok(const char *text)
{
    if (!text || strlen(text) < 16 || strlen(text) > 128) return false;
    for (; *text; text++) {
        if (!alnum_ascii(*text) && *text != '-' && *text != '_') return false;
    }
    return true;
}

bool net_hex64(const char *text)
{
    return text && strlen(text) == 64 && strspn(text, "0123456789abcdef") == 64;
}

bool net_hash(const void *bytes, size_t count, uint8_t digest[32])
{
#ifdef ESP_PLATFORM
    size_t n = 0;
    return psa_hash_compute(PSA_ALG_SHA_256, bytes, count, digest, 32, &n) == PSA_SUCCESS && n == 32;
#else
    return SHA256(bytes, count, digest) != NULL;
#endif
}

void net_hex(const uint8_t digest[32], char text[65])
{
    static const char digits[] = "0123456789abcdef";
    for (size_t i = 0; i < 32; ++i) {
        text[2*i] = digits[digest[i] >> 4];
        text[2*i+1] = digits[digest[i] & 15];
    }
    text[64] = 0;
}

bool net_commitment(const char *secret, char commitment[65])
{
    if (!net_hex64(secret)) return false;
    char buf[112];
    uint8_t digest[32];
    int n = snprintf(buf, sizeof(buf), "filament-kit station pairing commit\n%s", secret);
    bool ok = n > 0 && (size_t)n < sizeof(buf) && net_hash(buf, n, digest);
    net_erase(buf, sizeof(buf));
    if (ok) net_hex(digest, commitment);
    net_erase(digest, sizeof(digest));
    return ok;
}

bool net_code(const uint8_t pin[32], const char *secret, const char *nonce, char out[7])
{
    if (!net_hex64(secret) || !net_hex64(nonce) || !pin) return false;
    char fp[65], buf[256];
    uint8_t digest[32];
    net_hex(pin, fp);
    int n = snprintf(buf, sizeof(buf), "filament-kit station pairing v2\n%s\n%s\n%s", fp, secret, nonce);
    bool ok = n > 0 && (size_t)n < sizeof(buf) && net_hash(buf, n, digest);
    net_erase(buf, sizeof(buf));
    if (!ok) return false;
    uint32_t x = ((uint32_t)digest[0] << 24) | ((uint32_t)digest[1] << 16) |
                 ((uint32_t)digest[2] << 8) | digest[3];
    net_erase(digest, sizeof(digest));
    return snprintf(out, 7, "%06u", (unsigned)(x % 1000000u)) == 6;
}
