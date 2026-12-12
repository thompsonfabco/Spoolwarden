// Single-threaded host fixture. Tests step action() and tick() explicitly.
// Nothing here emulates FreeRTOS scheduling, hardware timing or TLS.
#pragma once
#include <assert.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

typedef int esp_err_t, QueueHandle_t, SemaphoreHandle_t, portMUX_TYPE, nvs_handle_t;
#define ESP_OK 0
#define ESP_FAIL (-1)
#define ESP_ERR_TIMEOUT 1
#define ESP_ERR_NVS_NOT_FOUND 2
#define ESP_ERR_NO_MEM 3
#define ESP_ERROR_CHECK(rc) assert((rc) == ESP_OK)
#define NVS_READWRITE 1
#define pdPASS 1
#define portMUX_INITIALIZER_UNLOCKED 0
#define portENTER_CRITICAL(lock) ((void)(lock))
#define portEXIT_CRITICAL(lock) ((void)(lock))
#define xQueueCreate(...) 1
#define xSemaphoreCreateMutex() 1
#define xSemaphoreTake(lock, timeout) ((void)(lock))
#define xSemaphoreGive(lock) ((void)(lock))
#define xTaskCreate(fn, ...) ((void)(fn), pdPASS)
#define xQueueReceive(...) 0
#define vTaskDelay(...) ((void)0)
#define heap_caps_malloc(n, flags) malloc(n)
#define nvs_flash_init() ESP_OK

#include "station.h"
static uint64_t now_ms;
static int64_t esp_timer_get_time(void) { return (int64_t)now_ms * 1000; }
static unsigned esp_random(void) { return 17; }
static void esp_fill_random(void *p, size_t n) {
    static uint8_t seed;
    memset(p, ++seed, n);
}
static const struct { const char *version; } descriptor = {"test"};
#define esp_app_get_description() (&descriptor)

static command_t queued;
static int xQueueSend(QueueHandle_t q, const command_t *cmd, int timeout) {
    assert(q && queued.op == ACT_NONE);
    queued = *cmd;
    return pdPASS;
}
#define uxQueueMessagesWaiting(q) (queued.op != ACT_NONE)

// Persist only commits. Reboot discards staged writes and MCU state.
static char durable[WS_ID], staged[WS_ID];
static bool fail_commit;
static unsigned writes;
static esp_err_t nvs_open(const char *name, int mode, nvs_handle_t *h) {
    assert(!strcmp(name, "ws_receipt") && mode == NVS_READWRITE);
    *h = 1;
    return ESP_OK;
}
static esp_err_t nvs_get_str(nvs_handle_t h, const char *key, char *out, size_t *n) {
    assert(h && !strcmp(key, "action") && *n > strlen(durable));
    if (!*durable) return ESP_ERR_NVS_NOT_FOUND;
    strcpy(out, durable);
    *n = strlen(out) + 1;
    return ESP_OK;
}
static esp_err_t nvs_set_str(nvs_handle_t h, const char *key, const char *id) {
    assert(h && !strcmp(key, "action") && strlen(id) < sizeof staged);
    strcpy(staged, id);
    ++writes;
    return ESP_OK;
}
static esp_err_t nvs_commit(nvs_handle_t h) {
    assert(h);
    if (fail_commit) return ESP_FAIL;
    strcpy(durable, staged);
    return ESP_OK;
}
