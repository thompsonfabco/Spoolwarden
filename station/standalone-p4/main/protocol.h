#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "weigh.h"
#include "cJSON.h"
#define WS_BASE "/api/station/p4/v1"
#define WS_BOARD "crowpanel-p4-5-v1"
#define WS_ID 65
#define WS_MAX_JSON 16384
#define WS_MAX_PHOTO (3u * 1024u * 1024u)
typedef enum {
    IDLE, LOOKUP, CAMERA, RECOGNIZING, REVIEW, WEIGH, READY, RETURN_CHECK,
    SAVING, UNCERTAIN, PARTIAL, DONE, PHONE, ERROR_STATE, STATE_COUNT
} stage_t;
typedef struct {
    char session[WS_ID], flow[WS_ID], confirmation[WS_ID], hold[WS_ID], photo[WS_ID];
    char phrase[WS_ID], mic[WS_ID], title[100], message[256], details[320];
    uint32_t revision, cursor, max_bytes, photo_count, min_g, capture_ms;
    stage_t stage;
    bool checked_out, can_capture, can_weigh, can_confirm, can_return, can_recognize;
} projection_t;
typedef enum { RECEIPT_UNKNOWN, RECEIPT_SAVED, RECEIPT_REJECTED, RECEIPT_PARTIAL } receipt_t;
const char *ws_stage(stage_t stage);
cJSON *ws_parse_object(const char *json);
bool ws_id(const char *id);
bool ws_project(projection_t *dest, const char *reply, bool opening);
receipt_t ws_receipt(const char *json, const char *action_id, char *message, size_t cap);
cJSON *ws_envelope(const projection_t *p, const char *type, uint32_t seq,
                   const char *action_id, cJSON *payload);
cJSON *ws_proof(const weigh_t *s, uint64_t now);
