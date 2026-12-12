#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "usb_policy.h"

static void intervals(void)
{
    assert(ws_mode_width(1080) == 1920);
    assert(ws_mode_width(720) == 1280);
    assert(ws_mode_width(480) == 640);
    assert(ws_mode_width(360) == 0);

    const uint32_t rates[] = {333333, 10000000, 0, 2000000, WS_MAX_INTERVAL + 1, UINT32_MAX};
    assert(ws_discrete_interval(rates, 6) == 10000000);
    assert(ws_discrete_interval(rates + 4, 2) == 0);
    assert(ws_discrete_interval(NULL, 1) == 0);
    assert(ws_discrete_interval(rates, 0) == 0);
    assert(ws_range_interval(3, 19, 7) == 17);
    assert(ws_range_interval(2000000, 2000000, 1) == 2000000);
    assert(ws_range_interval(2000000, UINT32_MAX, 3000000) == WS_MAX_INTERVAL);
    assert(!ws_range_interval(2, 1, 1));
    assert(!ws_range_interval(0, 1000000, 2));
    assert(!ws_range_interval(1, 1000000, 0));
    assert(!ws_range_interval(WS_MAX_INTERVAL + 1, UINT32_MAX, UINT32_MAX));

    assert(ws_payload_fits(102300, 1000000, 1023000));
    assert(!ws_payload_fits(102301, 1000000, 1023000));
    assert(!ws_payload_fits(0, 1000000, 1023000));
    assert(!ws_payload_fits(1, WS_MAX_INTERVAL + 1, 1023000));
    assert(!ws_payload_fits(1, 1000000, 0));
    assert(!ws_payload_fits(WS_JPEG_MAX + 1, WS_MAX_INTERVAL, UINT32_MAX));
    assert(!ws_payload_fits(SIZE_MAX, WS_MAX_INTERVAL, UINT32_MAX));
}

static void scale_layout(void)
{
    // Synthetic POS scale collection, unrelated feature, 3 bytes and a word.
    uint8_t desc[] = {
        0x05,0x8d, 0x09,0x20, 0xa1,1,
        0x85,1, 0x75,8, 0x95,1, 0xb1,2,
        0x09,0x32, 0xa1,2, 0x85,3, 0x95,3, 0x81,0,
        0x95,1, 0x75,16, 0x81,2, 0xc0,0xc0
    };
    assert(ws_is_scale_descriptor(desc, sizeof(desc)));
    for (size_t n = 0; n < sizeof(desc); ++n)
        assert(!ws_is_scale_descriptor(desc, n));
    assert(!ws_is_scale_descriptor(NULL, sizeof(desc)));
    assert(!ws_is_scale_descriptor(desc, 1025));
    desc[3] = 1;
    assert(ws_is_scale_descriptor(desc, sizeof(desc)));
    const struct { unsigned pos; uint8_t value; } bad[] = {
        {0, 0xfe}, {1, 1}, {3, 2}, {5, 2}, {19, 4}, {21, 4}, {23, 1},
        {27, 8}, {27, 0xff}, {31, 0x07}, {31, 0xa4}
    };
    for (unsigned i = 0; i < sizeof(bad) / sizeof(bad[0]); ++i) {
        uint8_t saved = desc[bad[i].pos];
        desc[bad[i].pos] = bad[i].value;
        assert(!ws_is_scale_descriptor(desc, sizeof(desc)));
        desc[bad[i].pos] = saved;
    }
}

static void jpeg_headers(void)
{
    // Synthetic SOF, SOS and entropy bytes, deliberately not a decodable image.
    uint8_t frame[] = {
        0xff,0xd8, 0xff,0xc0, 0,11, 8,1,224,2,128,1,1,0x11,0,
        0xff,0xda, 0,8,1,1,0,0,63,0, 0x12,0xff,0,0x34, 0xff,0xd9
    };
    assert(ws_jpeg_matches(frame, sizeof(frame), 640, 480));
    assert(!ws_jpeg_matches(frame, sizeof(frame), 1280, 720));
    assert(!ws_jpeg_matches(frame, sizeof(frame), 640, 360));
    assert(!ws_jpeg_matches(frame, WS_JPEG_MAX + 1, 640, 480));
    assert(!ws_jpeg_matches(NULL, sizeof(frame), 640, 480));
    for (size_t n = 0; n < sizeof(frame); ++n)
        assert(!ws_jpeg_matches(frame, n, 640, 480));
    const struct { unsigned pos; uint8_t value; } bad[] = {
        {0, 0}, {3, 0xc4}, {4, 0xff}, {5, 1}, {6, 12}, {8, 0}, {11, 2},
        {16, 0}, {18, 0}, {19, 0}, {27, 0xd8}, {27, 0xd9}, {30, 0}
    };
    for (unsigned i = 0; i < sizeof(bad) / sizeof(bad[0]); ++i) {
        uint8_t saved = frame[bad[i].pos];
        frame[bad[i].pos] = bad[i].value;
        assert(!ws_jpeg_matches(frame, sizeof(frame), 640, 480));
        frame[bad[i].pos] = saved;
    }
    memset(frame + 2, 0xff, sizeof(frame) - 4);
    assert(!ws_jpeg_matches(frame, sizeof(frame), 640, 480));
}

int main(void)
{
    intervals();
    scale_layout();
    jpeg_headers();
    puts("USB policy tests passed");
    return 0;
}
