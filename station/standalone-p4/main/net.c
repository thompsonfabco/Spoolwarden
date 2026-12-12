#include "protocol.h"
// CrowPanel C6 over SDIO. Wi-Fi is managed here, inventory belongs to the Hub.
#include "net_transport.h"
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "cJSON.h"
#include "esp_event.h"
#include "esp_hosted.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "esp_wifi_default.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "nvs.h"
#include "psa/crypto.h"

_Static_assert(CONFIG_ESP_HOSTED_HOST_SDIO_SLOT == 1 && CONFIG_ESP_HOSTED_HOST_SDIO_BUS_WIDTH == 4 &&
               CONFIG_ESP_HOSTED_HOST_SDIO_PIN_CMD == 54 && CONFIG_ESP_HOSTED_HOST_SDIO_PIN_CLK == 53 &&
               CONFIG_ESP_HOSTED_HOST_SDIO_PIN_D0 == 52 && CONFIG_ESP_HOSTED_HOST_SDIO_PIN_D1 == 51 &&
               CONFIG_ESP_HOSTED_HOST_SDIO_PIN_D2 == 50 && CONFIG_ESP_HOSTED_HOST_SDIO_PIN_D3 == 49 &&
               CONFIG_ESP_HOSTED_HOST_RESET_GPIO == 20 && CONFIG_SLAVE_IDF_TARGET_ESP32C6,
               "Select the CrowPanel IC1 SDIO profile in sdkconfig.radio");

#define PAIR_PATH "/api/station/pair-request"
#define LOCK() xSemaphoreTake(guard, portMAX_DELAY)
#define UNLOCK() xSemaphoreGive(guard)

typedef struct {
    char ssid[33], password[65];
    net_origin_t hub;
    uint8_t pin[32];
    char token[129];
} profile_t;

typedef struct {
    char id[65];
    net_peer_t peer;
    int64_t deadline;
    unsigned seq;
} pending_t;

static profile_t profile;
static pending_t pending;
static unsigned pair_seq;
static SemaphoreHandle_t guard;
static TaskHandle_t connector;
static _Atomic bool online, configured, paired, ready;
static bool join_needed;
static _Atomic uint32_t link_epoch;
static _Atomic uint32_t generation = 1;

bool net_online(void) { return online && configured && ready; }
uint32_t net_link_epoch(void) { return link_epoch; }
bool net_configured(void) { return configured; }
bool net_paired(void) { return paired; }
bool net_generation_current(uint32_t gen) { return generation == gen; }

bool net_radio_version(char out[32])
{
    if (!out) return false;
    *out = '\0';
    esp_hosted_coprocessor_fwver_t version;
    if (!ready || esp_hosted_get_coprocessor_fwversion(&version) != ESP_OK) return false;
    int size = snprintf(out, 32, "%lu.%lu.%lu", (unsigned long)version.major1,
                        (unsigned long)version.minor1, (unsigned long)version.patch1);
    return size > 0 && size < 32;
}

bool net_peer_snapshot(net_peer_t *peer)
{
    if (!net_online() || !net_paired()) return false;
    LOCK();
    bool ok = paired && online;
    if (ok) {
        peer->hub = profile.hub;
        peer->generation = generation;
        memcpy(peer->pin, profile.pin, sizeof(peer->pin));
        memcpy(peer->token, profile.token, sizeof(peer->token));
    }
    UNLOCK();
    return ok;
}

// All credentials are bound to one origin in one versioned blob. Never recover
// by erasing NVS, which would also discard a pending inventory action reference.
static esp_err_t save_locked(const profile_t *next)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open("ws_network", NVS_READWRITE, &h);
    if (err != ESP_OK) return err;
    if (next) err = nvs_set_blob(h, "profile_v1", next, sizeof(*next));
    else {
        err = nvs_erase_key(h, "profile_v1");
        if (err == ESP_ERR_NVS_NOT_FOUND) err = ESP_OK;
    }
    if (err == ESP_OK) err = nvs_commit(h);
    nvs_close(h);
    if (err == ESP_OK) {
        ++generation;
        ++pair_seq;
        net_erase(&pending, sizeof(pending));
        net_erase(&profile, sizeof(profile));
        if (next) profile = *next;
        paired = profile.token[0] != 0;
        configured = profile.ssid[0] != 0;
    }
    return err;
}

static void load_profile(void)
{
    nvs_handle_t h;
    if (nvs_open("ws_network", NVS_READONLY, &h) != ESP_OK) return;
    size_t size = sizeof(profile);
    esp_err_t err = nvs_get_blob(h, "profile_v1", &profile, &size);
    nvs_close(h);
    net_origin_t check;
    if (err != ESP_OK || size != sizeof(profile) || !profile.ssid[0] ||
        profile.ssid[32] || profile.password[64] || profile.token[128] ||
        profile.hub.host[sizeof(profile.hub.host)-1] || !profile.hub.port ||
        !net_parse_origin(profile.hub.host, &check) || strcmp(profile.hub.host, check.host) ||
        (profile.token[0] && !net_token_ok(profile.token))) {
        net_erase(&profile, sizeof(profile));
        return;
    }
    configured = true;
    paired = profile.token[0] != 0;
}

static void link_down(void)
{
    if (atomic_exchange(&online, false)) ++link_epoch;
}

static void wifi_event(void *arg, esp_event_base_t base, int32_t id, void *event_data)
{
    (void)arg;
    (void)event_data;
    if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) online = true;
    else if ((base == WIFI_EVENT && (id == WIFI_EVENT_STA_DISCONNECTED || id == WIFI_EVENT_STA_STOP)) ||
             (base == IP_EVENT && id == IP_EVENT_STA_LOST_IP)) link_down();
}

// Called only with guard held. Keep the strongest AP behavior of other devices.
static esp_err_t join_locked(void)
{
    wifi_config_t wifi = {0};
    memcpy(wifi.sta.ssid, profile.ssid, strlen(profile.ssid));
    memcpy(wifi.sta.password, profile.password, strlen(profile.password));
    wifi.sta.threshold.authmode = profile.password[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    wifi.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
    wifi.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
    esp_err_t err = esp_wifi_set_config(WIFI_IF_STA, &wifi);
    net_erase(&wifi, sizeof(wifi));
    if (err == ESP_OK) err = esp_wifi_start();
    return err;
}

static void connect_task(void *arg)
{
    (void)arg;
    unsigned retry = 500;
    for (;;) {
        if (ready && configured && !online) {
            LOCK();
            if (configured && !online) {
                if (join_needed) join_needed = join_locked() != ESP_OK;
                // A stopped companion may have lost the station configuration.
                if (!join_needed && esp_wifi_connect() == ESP_ERR_WIFI_NOT_STARTED)
                    join_needed = true;
            }
            UNLOCK();
            retry = retry >= 5000 ? 10000 : retry*2;
        } else retry = 500;
        uint32_t delay = online || !configured ? 1000 : 250 + esp_random() % (retry-249);
        if (ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(delay))) retry = 500;
    }
}

esp_err_t net_init(void)
{
    if (guard) return ESP_ERR_INVALID_STATE;
    guard = xSemaphoreCreateMutex();
    if (!guard) return ESP_ERR_NO_MEM;
    load_profile();
    // Debug-level HTTP_CLIENT output includes outbound headers.
    esp_log_level_set("HTTP_CLIENT", ESP_LOG_WARN);
    if (psa_crypto_init() != PSA_SUCCESS) return ESP_FAIL;
    esp_err_t err = esp_netif_init();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) return err;
    err = esp_event_loop_create_default();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) return err;
    if (!esp_netif_create_default_wifi_sta()) return ESP_ERR_NO_MEM;
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    cfg.nvs_enable = 0; // esp_hosted 3.1.0 set_storage alone is a compatibility no-op.
    err = esp_wifi_init(&cfg);
    if (err == ESP_OK) err = esp_wifi_set_mode(WIFI_MODE_STA);
    if (err == ESP_OK) err = esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event, NULL);
    if (err == ESP_OK) err = esp_event_handler_register(IP_EVENT, ESP_EVENT_ANY_ID, &wifi_event, NULL);
    if (err != ESP_OK) return err;
    if (xTaskCreate(connect_task, "ws-connect", 5120, NULL, 4, &connector) != pdPASS)
        return ESP_ERR_NO_MEM;
    LOCK();
    join_needed = configured;
    ready = true;
    UNLOCK();
    xTaskNotifyGive(connector);
    return ESP_OK;
}

esp_err_t net_configure(const char *ssid, const char *password, const char *url)
{
    if (!ready) return ESP_ERR_INVALID_STATE;
    profile_t next = {0};
    if (!ssid || !*ssid || strlen(ssid) > 32 || !password || strlen(password) > 64 ||
        (*password && strlen(password) < 8) ||
        (strlen(password) == 64 && strspn(password, "0123456789abcdefABCDEF") != 64) ||
        (url && !net_parse_origin(url, &next.hub)))
        return ESP_ERR_INVALID_ARG;
    LOCK();
    if (!url) {
        if (!paired) {
            UNLOCK();
            return ESP_ERR_INVALID_STATE;
        }
        next.hub = profile.hub;
    }
    memcpy(next.ssid, ssid, strlen(ssid));
    memcpy(next.password, password, strlen(password));
    if (profile.hub.port == next.hub.port && !strcmp(profile.hub.host, next.hub.host)) {
        memcpy(next.token, profile.token, sizeof(next.token));
        memcpy(next.pin, profile.pin, sizeof(next.pin));
    }
    esp_err_t err = save_locked(&next);
    if (err == ESP_OK) {
        link_down();
        (void)esp_wifi_disconnect();
        (void)esp_wifi_stop();
        join_needed = true;
    }
    UNLOCK();
    net_erase(&next, sizeof(next));
    xTaskNotifyGive(connector);
    return err;
}

esp_err_t net_forget(void)
{
    if (!guard) return ESP_ERR_INVALID_STATE;
    LOCK();
    esp_err_t err = save_locked(NULL);
    if (err == ESP_OK) {
        link_down();
        join_needed = false;
        if (ready) {
            (void)esp_wifi_disconnect();
            (void)esp_wifi_stop();
            wifi_config_t empty = {0};
            (void)esp_wifi_set_config(WIFI_IF_STA, &empty);
        }
    }
    UNLOCK();
    return err;
}

void net_pair_cancel(void)
{
    if (!guard) return;
    LOCK();
    ++pair_seq;
    net_erase(&pending, sizeof(pending));
    UNLOCK();
}

// These endpoints use flat JSON. Reject nested objects/arrays and escaped NUL
// before calling cJSON on a response from the initial unpaired peer.
static bool extract(const char *data, const char *field, char *dest, size_t cap)
{
    if (!data || *data != '{' || strchr(data+1, '{') || strchr(data, '[') ||
        strstr(data, "\\u0000")) return false;
    cJSON *root = ws_parse_object(data);
    char *value = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(root, field));
    bool ok = value && strlen(value) < cap;
    if (ok) strcpy(dest, value);
    if (value) net_erase(value, strlen(value));
    cJSON_Delete(root);
    return ok;
}

esp_err_t net_pair_begin(const char *name, char code[7])
{
    if (!name || !code || strlen(name) > 40 || strpbrk(name, "\"\\\n\r\t")) return ESP_ERR_INVALID_ARG;
    code[0] = 0;
    if (!net_online()) return ESP_ERR_INVALID_STATE;
    pending_t candidate = {0};
    LOCK();
    net_erase(&pending, sizeof(pending));
    candidate.seq = ++pair_seq;
    candidate.peer.hub = profile.hub;
    candidate.peer.generation = generation;
    UNLOCK();

    esp_err_t result = ESP_FAIL;
    char secret[65], nonce[65], commitment[65], body[320], response[512], path[128];
    uint8_t random[64];
    candidate.deadline = esp_timer_get_time() + 600000000LL;
    if (psa_generate_random(random, sizeof(random)) != PSA_SUCCESS) goto done;
    net_hex(random, candidate.id);
    net_hex(random + 32, secret);
    if (!net_commitment(secret, commitment)) goto done;
    snprintf(body, sizeof(body), "{\"request_id\":\"%s\",\"commit\":\"%s\",\"name\":\"%s\"}",
             candidate.id, commitment, name);
    int status = net_pair_exchange(&candidate.peer, true, PAIR_PATH, body, response, sizeof(response));
    if (status != 202 || !extract(response, "nonce", nonce, sizeof(nonce)) || !net_hex64(nonce)) goto done;
    LOCK();
    bool active = candidate.seq == pair_seq && candidate.peer.generation == generation;
    UNLOCK();
    if (!active) goto done;
    snprintf(path, sizeof(path), PAIR_PATH "/%s/reveal", candidate.id);
    snprintf(body, sizeof(body), "{\"secret\":\"%s\"}", secret);
    status = net_pair_exchange(&candidate.peer, false, path, body, response, sizeof(response));
    if (status != 200 || !net_code(candidate.peer.pin, secret, nonce, code)) goto done;
    LOCK();
    if (candidate.seq == pair_seq && candidate.peer.generation == generation) {
        pending = candidate;
        result = ESP_OK;
    }
    UNLOCK();
done:
    if (result != ESP_OK) code[0] = 0;
    net_erase(random, sizeof(random));
    net_erase(secret, sizeof(secret));
    net_erase(body, sizeof(body));
    net_erase(&candidate, sizeof(candidate));
    return result;
}

int net_pair_poll(void)
{
    if (!ready) return -1;
    LOCK();
    pending_t p = pending;
    UNLOCK();
    int status = 410;
    char response[512] = {0};
    if (p.id[0] && esp_timer_get_time() < p.deadline) {
        char path[128];
        snprintf(path, sizeof(path), PAIR_PATH "/%s", p.id);
        status = net_pair_exchange(&p.peer, false, path, NULL, response, sizeof(response));
    }
    LOCK();
    if (!p.id[0] || p.seq != pair_seq || generation != p.peer.generation) {
        status = 410;
    } else if (status == 200) {
        profile_t updated = profile;
        if (!extract(response, "token", updated.token, sizeof(updated.token)) ||
            !net_token_ok(updated.token) || esp_timer_get_time() >= p.deadline) {
            status = -1;
        } else {
            memcpy(updated.pin, p.peer.pin, sizeof(updated.pin));
            if (save_locked(&updated) != ESP_OK) status = -1;
        }
        net_erase(&updated, sizeof(updated));
    } else if (status == 410 || status == 404 || status == 401 || status == 403 || status == -2) {
        net_erase(&pending, sizeof(pending));
        ++pair_seq;
    }
    UNLOCK();
    net_erase(response, sizeof(response));
    net_erase(&p, sizeof(p));
    return status;
}
