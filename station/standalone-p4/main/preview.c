#include "preview.h"
#include "driver/jpeg_decode.h"
#include "esp_heap_caps.h"
#include "usb_policy.h"
#include <stdlib.h>

uint16_t *thumbnail(const uint8_t *src, size_t n, unsigned w, unsigned h) {
    jpeg_decode_picture_info_t info;
    if (!w || !h || w>1920 || h>1080 || !ws_jpeg_matches(src,n,w,h) ||
        jpeg_decoder_get_info(src,n,&info)!=ESP_OK || info.width!=w || info.height!=h) return NULL;
    jpeg_decoder_handle_t engine=NULL;
    jpeg_decode_engine_cfg_t cfg={.timeout_ms=250};
    if (jpeg_new_decoder_engine(&cfg,&engine)!=ESP_OK) return NULL;
    size_t actual=0;
    unsigned stride=(w+15)&~15u;
    jpeg_decode_memory_alloc_cfg_t mem={.buffer_direction=JPEG_DEC_ALLOC_OUTPUT_BUFFER};
    uint16_t *pixels=jpeg_alloc_decoder_mem(stride*((h+15)&~15u)*2,&mem,&actual);
    jpeg_decode_cfg_t output={.output_format=JPEG_DECODE_OUT_FORMAT_RGB565,
                              .rgb_order=JPEG_DEC_RGB_ELEMENT_ORDER_BGR};
    uint16_t *thumb=NULL;
    uint32_t bytes=0;
    if (pixels && jpeg_decoder_process(engine,&output,src,n,(uint8_t*)pixels,actual,&bytes)==ESP_OK &&
        bytes>=2u*stride*h) {
        thumb=heap_caps_calloc(PREVIEW_W*PREVIEW_H,2,MALLOC_CAP_SPIRAM);
        unsigned width=PREVIEW_H*w/h;
        if (width>PREVIEW_W) width=PREVIEW_W;
        if (thumb) for (unsigned y=0;y<PREVIEW_H;y++) for (unsigned x=0;x<width;x++)
            thumb[y*PREVIEW_W+x+(PREVIEW_W-width)/2]=pixels[(y*h/PREVIEW_H)*stride+x*w/width];
    }
    free(pixels);
    jpeg_del_decoder_engine(engine);
    return thumb;
}
