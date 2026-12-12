#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef struct {
    char host[128];
    uint16_t port;
} net_origin_t;

bool net_parse_origin(const char *url, net_origin_t *out);
bool net_path_ok(const char *path);
bool net_token_ok(const char *token);
bool net_hex64(const char *value);
bool net_hash(const void *bytes, size_t count, uint8_t digest[32]);
void net_hex(const uint8_t digest[32], char text[65]);
bool net_commitment(const char *secret, char commitment[65]);
bool net_code(const uint8_t pin[32], const char *secret, const char *nonce, char out[7]);
void net_erase(void *p, size_t n);
