#include "usb_policy.h"

unsigned ws_mode_width(unsigned height)
{
    switch (height) {
        case 1080: return 1920;
        case 720: return 1280;
        case 480: return 640;
        default: return 0;
    }
}

uint32_t ws_discrete_interval(const uint32_t *v, size_t count)
{
    uint32_t best = 0;
    if (!v) return 0;
    for (size_t i = 0; i < count; ++i) {
        if (v[i] > best && v[i] <= WS_MAX_INTERVAL) best = v[i];
    }
    return best;
}

uint32_t ws_range_interval(uint32_t lo, uint32_t hi, uint32_t step)
{
    if (!lo || !step || hi < lo || lo > WS_MAX_INTERVAL) return 0;
    if (hi > WS_MAX_INTERVAL) hi = WS_MAX_INTERVAL;
    return lo + ((hi - lo) / step) * step;
}

bool ws_payload_fits(size_t size, uint32_t interval, uint32_t bytes_per_sec)
{
    return size && size <= WS_JPEG_MAX && interval && interval <= WS_MAX_INTERVAL
           && size * UINT64_C(10000000) <= (uint64_t)interval * bytes_per_sec;
}

// HID POS 1.02 table 3 calls 0x01 the Weighing Device application, while
// its example in 6.2.1 uses Scale Device (0x20) as the top-level usage.
// ID 3 must carry 40 bits of input data in addition to the report ID.
// Refuse unsupported long items and stacked global state rather than guess.
bool ws_is_scale_descriptor(const uint8_t *data, size_t n)
{
    if (!data || !n || n > 1024) return false;
    unsigned depth = 0, bits = 0;
    uint32_t page = 0, usage = 0, id = 0, size = 0, count = 0;
    bool in_scale = false;
    for (size_t p = 0; p < n;) {
        const uint8_t tag = data[p++];
        const size_t len = (tag & 3) == 3 ? 4 : (tag & 3);
        if (tag == 0xfe || len > n - p) return false;
        uint32_t val = 0;
        for (size_t i = 0; i < len; i++) val |= (uint32_t)data[p++] << (8 * i);
        switch (tag & 0xfc) {
            case 0x04: page = val; break;
            case 0x08: usage = val; break;
            case 0x74: size = val; break;
            case 0x84: id = val; break;
            case 0x94: count = val; break;
            case 0xa4: case 0xb4: return false;
            case 0xa0:
                if (!depth) in_scale = page == 0x8d && (usage == 1 || usage == 0x20) && val == 1;
                depth++;
                break;
            case 0xc0:
                if (!depth) return false;
                if (!--depth) in_scale = false;
                break;
            case 0x80:
                if (id == 3) {
                    if (!in_scale || (val & 1) || !size || !count || size > 32 || count > 40) return false;
                    bits += size * count;
                    if (bits > 40) return false;
                }
                break;
        }
        if ((tag & 0x0c) == 0) usage = 0;
    }
    return !depth && bits == 40;
}

static unsigned be16(const uint8_t *p)
{
    return ((unsigned)p[0] << 8) | p[1];
}

// Validate marker lengths, SOF dimensions and a nonempty scan before staging.
// Decoding and validation of the entropy-coded image remain the Hub's job.
bool ws_jpeg_matches(const uint8_t *data, size_t n, unsigned width, unsigned height)
{
    if (!data || n < 16 || n > WS_JPEG_MAX || !width || width != ws_mode_width(height)
        || be16(data) != 0xffd8 || be16(data + n - 2) != 0xffd9) return false;
    bool sof = false;
    for (size_t pos = 2; pos < n - 2;) {
        if (data[pos++] != 0xff) return false;
        while (pos < n && data[pos] == 0xff) pos++;
        if (n - pos < 3) return false;
        const unsigned marker = data[pos++];
        if (marker == 0 || (marker >= 0xd0 && marker <= 0xd9)) return false;
        const size_t len = be16(data + pos);
        if (len < 2 || len > n - pos - 2) return false;
        if (marker == 0xc0 || marker == 0xc1 || marker == 0xc2) {
            if (sof || len < 11 || data[pos+2] != 8 || be16(data + pos + 3) != height
                || be16(data + pos + 5) != width || len != 8u + 3u * data[pos+7]) return false;
            sof = true;
        }
        if (marker == 0xda) {
            if (!sof || len < 8 || len != 6u + 2u * data[pos+2] || pos + len >= n - 2) return false;
            // Reject concatenated or prematurely ended frames.
            for (size_t i = pos + len; i < n - 2; i++) {
                if (data[i] == 0xff && (data[i+1] == 0xd8 || data[i+1] == 0xd9)) return false;
            }
            return true;
        }
        pos += len;
    }
    return false;
}
