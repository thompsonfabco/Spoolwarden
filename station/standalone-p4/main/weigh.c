#include "weigh.h"
#include <math.h>
#include <string.h>

bool format_tag(char out[WS_UID_LEN], const uint8_t *p, size_t n) {
    static const char hex[] = "0123456789abcdef";
    if (!p || !(n == 4 || n == 7 || n == 10)) return false;
    for (size_t i = 0; i < n; ++i) {
        if (i) *out++ = ':';
        if (p[i] >= 16) *out++ = hex[p[i] >> 4];
        *out++ = hex[p[i] & 15];
    }
    *out = 0;
    return true;
}

void weigh_lost(weigh_t *s) {
    *s = (weigh_t){ .epoch = s->epoch + 1 };
}

void weigh_release(weigh_t *s) {
    s->held = false;
    if (s->occupied) s->armed = false; // A placement belongs to one spool.
}

static enum weigh_status parse(const uint8_t *b, size_t n, double *grams) {
    if (!b || n != 6 || b[0] != 3 || b[1] < FAULT || b[1] > REZERO) return INVALID;
    int exp = b[3] < 128 ? b[3] : (int)b[3] - 256;
    if (exp < -6 || exp > 3) return INVALID;
    static const double powers[] = {1e-6,1e-5,1e-4,1e-3,.01,.1,1,10,100,1000};
    double factor;
    switch (b[2]) {
    case 1: factor = .001; break;
    case 2: factor = 1; break;
    case 3: factor = 1000; break;
    case 11: factor = 28.349523125; break;
    case 12: factor = 453.59237; break;
    default: return INVALID;
    }
    unsigned raw = b[4] | ((unsigned)b[5] << 8);
    if (b[1] == ZERO && raw) return INVALID;
    *grams = (b[1] == NEGATIVE ? -1.0 : 1.0) * raw * powers[exp+6] * factor;
    return (enum weigh_status)b[1];
}

void weigh_read(weigh_t *s, const uint8_t *b, size_t n, uint64_t ms) {
    double g = 0;
    enum weigh_status st = parse(b, n, &g);
    uint8_t u = st == INVALID ? 0 : b[2];
    if (!s->epoch) s->epoch = 1;
    if (s->unit && u != s->unit) s->armed = false;
    if (ms < s->time_ms) st = INVALID;
    if (st != STABLE || u != s->unit || s->held_g != g || ms - s->time_ms > WS_SAMPLE_MS)
        s->held = false;
    s->sequence++;
    s->time_ms = ms;
    s->status = st;
    s->unit = u;
    s->grams = g;
    if (st == ZERO || (st == STABLE && g == 0)) {
        s->armed = true;
        s->occupied = false;
        s->held = false;
    } else if ((st == STABLE || st == MOVING) && g <= 4500) {
        if (s->armed && !s->occupied) { s->occupied = true; s->placement++; }
    } else {
        s->held = false;
        s->armed = false;
    }
}

// Only NULL indicates a usable sample. Time is monotonic and never refreshed by a poll.
const char *weigh_message(const weigh_t *s, uint64_t ms, double min_g) {
    static const char *const msg[] = {"No scale", "Scale fault", "Zero", "Settling",
        "Stable", "Negative", "Overload", "Check scale", "Re-zero", "Bad scale report"};
    if (s->status == DISCONNECTED) return msg[0];
    if (ms < s->time_ms || ms - s->time_ms > WS_SAMPLE_MS) return "Stale - lift and replace";
    if (s->status != STABLE) return msg[s->status];
    if (s->grams > 4500) return "Over 4.5 kg";
    if (!s->armed) return "Clear and zero pan";
    if (!s->occupied || !(min_g > 0 && s->grams >= min_g)) return "Below minimum";
    return NULL;
}

bool weigh_take(weigh_t *s, uint32_t flow, uint64_t ms, double min_g) {
    s->held = false;
    if (!flow || weigh_message(s, ms, min_g)) return false;
    s->held_g = s->grams;
    s->held_flow = flow;
    s->held_ms = ms;
    return s->held = true;
}

bool weigh_valid(const weigh_t *s, uint32_t flow, uint64_t ms, double min_g) {
    return s->held && s->held_flow == flow && s->held_g == s->grams &&
           ms >= s->held_ms && ms - s->held_ms <= WS_HOLD_MS &&
           !weigh_message(s, ms, min_g);
}
