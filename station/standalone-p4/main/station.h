#pragma once
#include "protocol.h"
#include "esp_err.h"
#define PREVIEW_W 256
#define PREVIEW_H 144
typedef enum {
    ACT_NONE, ACT_CONFIG, ACT_PAIR, ACT_STOP_PAIR, ACT_RESET, ACT_RETRY,
    ACT_TAG, ACT_ACCEPT_TAG, ACT_IGNORE_TAG, ACT_CAPTURE, ACT_REMOVE,
    ACT_RECOGNIZE, ACT_CANCEL, ACT_CORRECT, ACT_ACCEPT, ACT_REJECT, ACT_WEIGH,
    ACT_RETURN, ACT_COMMIT, ACT_PHONE, ACT_TEST_CAMERA, ACT_MODE, ACT_UPDATE,
    ACT_PTT, ACT_BEEP, ACT_FRAME, ACT_VOLUME
} operation_t;
typedef struct {
    operation_t op;
    uint32_t generation, revision;
    char text[160], ssid[33], password[65], key[20];
    unsigned number;
    void *data;
} command_t;
typedef struct {
    projection_t p;
    char notice[160], code[7], uid[WS_UID_LEN], next[WS_UID_LEN], pending_action[WS_ID];
    bool busy, paired, online, active, pending, legacy, capturing, audio, configured;
    uint32_t generation, image;
    unsigned mode, volume;
} view_t;
uint64_t app_now(void);
void app_view(view_t *out, weigh_t *weight);
void app_preview(uint16_t *pixels);
bool app_dispatch(const command_t *request);
esp_err_t app_start(void);
void ui_start(void);
