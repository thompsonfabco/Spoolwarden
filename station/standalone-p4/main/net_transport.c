// One esp_http_client per exchange. No implicit retries, redirects, cookie jar
// or TLS session resumption across pairing, credentials or concurrent clients.
#include "net_transport.h"
#include "esp_http_client.h"
#include "esp_timer.h"
#include "mbedtls/ssl.h"
#include "mbedtls/x509_crt.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

#if !CONFIG_MBEDTLS_CERTIFICATE_BUNDLE || !CONFIG_ESP_HTTP_CLIENT_ENABLE_HTTPS || CONFIG_ESP_TLS_SKIP_SERVER_CERT_VERIFY
#error "Pinned Hub sessions require the esp-tls certificate callback and HTTPS"
#endif

typedef struct {
    net_peer_t *peer;
    bool first_contact;
    bool verified;
    bool mismatch;
} pin_check_t;

// The esp-tls hook has no user context. HTTP open and handshake are synchronous
// in the caller task. Keep the current verifier task-local, never process-global.
static _Thread_local pin_check_t *handshake;
static mbedtls_x509_crt empty_ca;

static int verify_leaf(void *arg, mbedtls_x509_crt *crt, int depth, uint32_t *flags)
{
    pin_check_t *state = arg;
    if (!state || !crt || !flags || !net_generation_current(state->peer->generation))
        return MBEDTLS_ERR_X509_CERT_VERIFY_FAILED;
    // An exact DER pin is the trust anchor, as on the Linux station. A Hub
    // certificate may be self-signed and the offline P4 has no trusted RTC yet.
    if (depth == 0) {
        uint8_t sha[32];
        if (!crt->raw.p || !crt->raw.len || !net_hash(crt->raw.p, crt->raw.len, sha))
            return MBEDTLS_ERR_X509_CERT_VERIFY_FAILED;
        if (state->first_contact && !state->verified) {
            memcpy(state->peer->pin, sha, sizeof(sha));
        } else if (memcmp(state->peer->pin, sha, sizeof(sha)) != 0) {
            state->mismatch = true;
            return MBEDTLS_ERR_X509_CERT_VERIFY_FAILED;
        }
        state->verified = true;
    }
    // Only the chain, hostname and clock checks are superseded by the pin.
    *flags &= ~(MBEDTLS_X509_BADCERT_NOT_TRUSTED | MBEDTLS_X509_BADCERT_CN_MISMATCH |
                MBEDTLS_X509_BADCERT_FUTURE | MBEDTLS_X509_BADCERT_EXPIRED);
    return 0;
}

static esp_err_t attach_verifier(void *ctx)
{
    if (!ctx || !handshake) return ESP_ERR_INVALID_STATE;
    // Same non-NULL empty trust store pattern as esp_crt_bundle_attach.
    // No external trust roots are used and no station data goes over HTTP.
    mbedtls_ssl_conf_authmode(ctx, MBEDTLS_SSL_VERIFY_REQUIRED);
    mbedtls_ssl_conf_ca_chain(ctx, &empty_ca, NULL);
    mbedtls_ssl_conf_verify(ctx, verify_leaf, handshake);
    return ESP_OK;
}

static bool extra(esp_http_client_handle_t client, const char *headers)
{
    if (!headers) return true;
    if (strlen(headers) > 1024) return false;
    while (*headers) {
        const char *end = strstr(headers, "\r\n");
        const char *colon = strchr(headers, ':');
        if (!end || !colon || colon >= end || colon - headers < 3 ||
            colon - headers >= 64 || strncasecmp(headers, "X-", 2)) return false;
        char key[64], value[512];
        for (const char *p = headers; p < colon; p++)
            if (!( (*p >= 'a' && *p <= 'z') || (*p >= 'A' && *p <= 'Z') ||
                   (*p >= '0' && *p <= '9') || *p == '-')) return false;
        memcpy(key, headers, colon - headers);
        key[colon - headers] = 0;
        ++colon;
        while (colon < end && *colon == ' ') ++colon;
        if (end == colon || end - colon >= sizeof(value)) return false;
        for (const char *p = colon; p < end; p++)
            if (*p < ' ' || *p > '~') return false;
        memcpy(value, colon, end - colon);
        value[end - colon] = 0;
        if (esp_http_client_set_header(client, key, value) != ESP_OK) return false;
        headers = end + 2;
    }
    return true;
}

static int transfer(net_peer_t *peer, bool first, const char *method, const char *path,
                    const char *content_type, const void *body, size_t size, const char *headers,
                    net_sink_t sink, void *ctx, size_t limit, bool capture_errors)
{
    if (!net_online() || !net_generation_current(peer->generation) || !net_path_ok(path) ||
        !method || size > 3u*1024u*1024u || (!body && size) ||
        (content_type && (strlen(content_type) > 128 || strpbrk(content_type, "\r\n")))) return -1;
    if (first && (peer->token[0] || strcmp(path, "/api/station/pair-request") ||
                  strcmp(method, "POST"))) return -1;
    esp_http_client_method_t verb;
    if (!strcmp(method, "GET") && !size) verb = HTTP_METHOD_GET;
    else if (!strcmp(method, "POST")) verb = HTTP_METHOD_POST;
    else if (!strcmp(method, "PUT")) verb = HTTP_METHOD_PUT;
    else return -1;
    esp_http_client_config_t cfg = {
        .host = peer->hub.host,
        .port = peer->hub.port,
        .path = path,
        .method = verb,
        .transport_type = HTTP_TRANSPORT_OVER_SSL,
        .timeout_ms = 15000,
        .buffer_size = 2048,
        .buffer_size_tx = 2048,
        .disable_auto_redirect = true,
        .max_authorization_retries = -1,
        .crt_bundle_attach = attach_verifier,
    };
    esp_http_client_handle_t client = esp_http_client_init(&cfg);
    if (!client) return -1;
    pin_check_t check = {.peer = peer, .first_contact = first};
    int result = -1;
    char *buffer = NULL;
    int64_t deadline = esp_timer_get_time() + (limit > 1024*1024 ? 180000000LL : 45000000LL);
    if (content_type && esp_http_client_set_header(client, "Content-Type", content_type) != ESP_OK) goto cleanup;
    if (peer->token[0]) {
        char auth[140];
        snprintf(auth, sizeof(auth), "Bearer %s", peer->token);
        esp_err_t err = esp_http_client_set_header(client, "Authorization", auth);
        net_erase(auth, sizeof(auth));
        if (err != ESP_OK) goto cleanup;
    }
    if (!extra(client, headers) || handshake) goto cleanup;
    handshake = &check;
    esp_err_t opened = esp_http_client_open(client, (int)size);
    handshake = NULL;
    if (opened != ESP_OK || !check.verified) goto cleanup;
    for (size_t sent = 0; sent < size;) {
        if (esp_timer_get_time() > deadline || !net_generation_current(peer->generation)) goto cleanup;
        size_t n = size - sent;
        if (n > 8192) n = 8192;
        int count = esp_http_client_write(client, (const char *)body + sent, (int)n);
        if (count <= 0 || (size_t)count > n) goto cleanup;
        sent += (size_t)count;
    }
    int64_t content_len = esp_http_client_fetch_headers(client);
    int status = esp_http_client_get_status_code(client);
    if (content_len < 0 || status < 200 || status > 599 ||
        !net_generation_current(peer->generation)) goto cleanup;
    if ((status >= 300 && !capture_errors) || !sink || status == 204) {
        result = status;
        goto cleanup;
    }
    if ((uint64_t)content_len > limit) goto cleanup;
    buffer = malloc(2048);
    if (!buffer) goto cleanup;
    size_t total = 0;
    for (;;) {
        if (esp_timer_get_time() > deadline || !net_generation_current(peer->generation)) goto cleanup;
        int n = esp_http_client_read(client, buffer, 2048);
        if (n < 0 || (size_t)n > limit - total || !net_generation_current(peer->generation)) goto cleanup;
        if (!n) break;
        if (!sink(buffer, (size_t)n, ctx)) goto cleanup;
        total += (size_t)n;
    }
    if (esp_http_client_is_complete_data_received(client) &&
        (!content_len || (uint64_t)content_len == total)) result = status;
cleanup:
    if (buffer) {
        net_erase(buffer, 2048);
        free(buffer);
    }
    esp_http_client_cleanup(client);
    return check.mismatch ? -2 : result;
}

int net_request(const char *method, const char *path, const char *type, const void *body,
                size_t len, const char *headers, net_sink_t sink, void *ctx, size_t max_response)
{
    net_peer_t peer;
    if (!net_peer_snapshot(&peer)) return -1;
    int rc = transfer(&peer, false, method, path, type, body, len, headers, sink, ctx, max_response, false);
    net_erase(&peer, sizeof(peer));
    return rc;
}

typedef struct { char *out; size_t used; } json_buf_t;
static bool copy_json(const void *data, size_t size, void *ctx)
{
    json_buf_t *buffer = ctx;
    if (memchr(data, 0, size)) return false;
    memcpy(buffer->out + buffer->used, data, size);
    buffer->used += size;
    return true;
}

static int json_exchange(net_peer_t *peer, bool first, const char *method,
                         const char *path, const char *body, char *out, size_t cap)
{
    if (!out || !cap || (body && strlen(body) > 16384)) return -1;
    json_buf_t data = { .out = out };
    int rc = transfer(peer, first, method, path, "application/json", body, body ? strlen(body) : 0,
                      NULL, copy_json, &data, cap-1, true);
    out[rc < 0 ? 0 : data.used] = '\0';
    return rc;
}

int net_pair_exchange(net_peer_t *peer, bool first_contact, const char *path,
                      const char *body, char *out, size_t cap)
{
    if (peer->token[0]) return -1;
    return json_exchange(peer, first_contact, body ? "POST" : "GET", path, body, out, cap);
}

int net_json(const char *method, const char *path, const char *body, char *out, size_t cap)
{
    net_peer_t peer;
    if (!net_peer_snapshot(&peer)) {
        if (out && cap) out[0] = 0;
        return -1;
    }
    int rc = json_exchange(&peer, false, method, path, body, out, cap);
    net_erase(&peer, sizeof(peer));
    return rc;
}
