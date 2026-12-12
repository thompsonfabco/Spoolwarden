#pragma once
#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>
#define WS_UID_LEN 30
#define WS_SAMPLE_MS 3000
#define WS_HOLD_MS 30000
enum weigh_status { DISCONNECTED, FAULT, ZERO, MOVING, STABLE, NEGATIVE, OVERLOAD, CALIBRATE, REZERO, INVALID };
typedef struct {
    enum weigh_status status;
    uint8_t unit;
    double grams;
    uint32_t epoch, placement, sequence;
    uint64_t time_ms;
    bool armed, occupied, held;
    uint64_t held_ms;
    double held_g;
    uint32_t held_flow;
} weigh_t;
bool format_tag(char out[WS_UID_LEN], const uint8_t *data, size_t len);
void weigh_read(weigh_t *s, const uint8_t *buf, size_t len, uint64_t ms);
void weigh_lost(weigh_t *s);
void weigh_release(weigh_t *s);
const char *weigh_message(const weigh_t *s, uint64_t ms, double min_g);
bool weigh_take(weigh_t *s, uint32_t flow, uint64_t ms, double min_g);
bool weigh_valid(const weigh_t *s, uint32_t flow, uint64_t ms, double min_g);
