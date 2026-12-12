#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

// Initialize once after nvs_flash_init. Network operations block, use a worker task.
// net_configure accepts https://host[:port] (DNS/IPv4). Empty password = open AP.
// Passing NULL as hub_url preserves a paired station's origin and credentials.
// Saving profile settings succeeds independently of subsequent Wi-Fi association.
esp_err_t net_init(void);
esp_err_t net_configure(const char *ssid, const char *password, const char *hub_url);
bool net_online(void);
// Changes on each loss of connectivity, including quick drop/reconnect cycles.
uint32_t net_link_epoch(void);
bool net_paired(void);
bool net_configured(void);
// Blocking ESP-Hosted RPC, returns the active C6 release as major.minor.patch.
bool net_radio_version(char out[32]);
esp_err_t net_forget(void);

// Pair via Hub station v2. The owner compares these six digits on the trusted Hub.
esp_err_t net_pair_begin(const char *name, char code[7]);
int net_pair_poll(void); // 202 waiting, 200 paired, 410 expired. Negative on I/O failure.
void net_pair_cancel(void);

// Paths must be within /api/station/. Only X-... headers, one CRLF per line.
// The stream sink receives successful response bytes only. Check returned HTTP
// status before consuming buffered results. Never blindly retry a failed write.
// Both APIs return -2 for a mismatched pin. Stop until the pairing is repaired.
typedef bool (*net_sink_t)(const void *data, size_t size, void *ctx);
int net_request(const char *method, const char *path, const char *content_type,
                const void *body, size_t size, const char *extra_headers,
                net_sink_t sink, void *ctx, size_t max_response);
// Return HTTP status including refusal bodies in out, negative for transport errors.
int net_json(const char *method, const char *path, const char *body, char *out, size_t cap);
