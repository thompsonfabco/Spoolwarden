// Use the actual station widgets and LVGL renderer with simulated peripherals.
#define WS_HOST_SCREEN 1
#include "../main/ui.c"
#include <assert.h>
static uint16_t fb[800*480];
static uint64_t clock_ms=500;
static view_t model;
static weigh_t reading;
static bool ambiguous;
static operation_t sent;
static int calls;
static bool cancelled;
static lv_display_t *display;
uint64_t app_now(void) { return clock_ms; }
void app_view(view_t *out,weigh_t *s) { *out=model; *s=reading; }
void app_preview(uint16_t *p) { memset(p,0,PREVIEW_W*PREVIEW_H*2); }
bool app_dispatch(const command_t *c) { sent=c->op; calls++; return true; }
bool board_touch_online(void) { return true; }
bool board_nfc_online(void) { return true; }
bool board_nfc_ambiguous(void) { return ambiguous; }
void board_backlight(unsigned percent) { assert(percent<=100); }
void audio_stop(void) {}
void audio_ptt_cancel(void) { cancelled=true; }
esp_err_t audio_ptt_start(void) { return ESP_OK; }
size_t audio_ptt_finish(int16_t *p,size_t n) { (void)p; (void)n; return 0; }
void ws_usb_status(char *buf,size_t n) {
    snprintf(buf,n,"%s",reading.epoch?"M10 LS | UVC FS (1080p requested)":"USB off - J16 host wiring unverified");
}
static void flush(lv_display_t *d,const lv_area_t *area,uint8_t *data) {
    (void)area; (void)data; lv_display_flush_ready(d);
}
static void render(const char *name) {
    ui_refresh();
    lv_tick_inc(100); lv_refr_now(display);
    assert(lv_obj_get_width(root)==800 && lv_obj_get_height(root)==480);
    for (unsigned i=0;i<6;i++) if (btn[i].op) {
        lv_area_t a;
        lv_obj_get_coords(btn[i].obj,&a);
        assert(a.x1>=0 && a.y1>=0 && a.x2<800 && a.y2<480 && a.y2-a.y1+1>=48);
    }
    if (!name) return;
    char fname[100];
    snprintf(fname,sizeof fname,"build-host/%s.ppm",name);
    FILE *f=fopen(fname,"wb"); assert(f);
    fputs("P6\n800 480\n255\n",f);
    for (unsigned i=0;i<800*480;i++) {
        uint16_t px=fb[i];
        fputc((px>>11)*255/31,f);
        fputc(((px>>5)&63)*255/63,f);
        fputc((px&31)*255/31,f);
    }
    assert(!fclose(f));
}
static void event(unsigned slot,lv_event_code_t evt) { lv_obj_send_event(btn[slot].obj,evt,NULL); }
static void click(unsigned slot) {
    event(slot,LV_EVENT_PRESSED); event(slot,LV_EVENT_RELEASED); event(slot,LV_EVENT_CLICKED);
    clock_ms+=400;
}
int main(void) {
    lv_init();
    display=lv_display_create(800,480);
    lv_display_set_color_format(display,LV_COLOR_FORMAT_RGB565);
    lv_display_set_buffers(display,fb,NULL,sizeof fb,LV_DISPLAY_RENDER_MODE_FULL);
    lv_display_set_flush_cb(display,flush);
    model=(view_t){.generation=1,.mode=1080,.volume=60,.audio=true,.p.min_g=20};
    ui_init(); render("setup");
    click(0); render("settings"); assert(page==SETTINGS);
    click(1); render("wifi"); assert(page==ENTRY);
    lv_textarea_set_text(input,"lab");
    lv_obj_send_event(keyboard,LV_EVENT_READY,NULL);
    assert(entry_step==1);
    lv_obj_send_event(keyboard,LV_EVENT_CANCEL,NULL);
    assert(!form.ssid[0] && page==HOME && !calls);
    model.online=model.configured=true;
    strcpy(model.code,"010325"); render("pair"); assert(btn[0].op==ACT_STOP_PAIR);
    model.code[0]=0;
    model.paired=model.legacy=true;
    render("compatibility");
    model.legacy=false; model.active=true;
    const uint8_t empty[]={3,2,2,0,0,0}, full[]={3,4,2,0,0x84,3};
    weigh_read(&reading,empty,sizeof empty,clock_ms);
    render("idle");
    weigh_read(&reading,full,sizeof full,clock_ms);
    strcpy(model.uid,"a:2b:31:7");
    model.p.stage=WEIGH; model.p.can_weigh=true; model.p.revision=3;
    strcpy(model.p.title,"Ocean blue PETG");
    strcpy(model.p.details,"Spool #42   /   Shelf B3\nLast balance   803 g\n\nPlace the spool on the empty scale.");
    render("weigh"); assert(btn[3].op==ACT_WEIGH);
    click(3); assert(calls==1 && sent==ACT_WEIGH);
    model.p.stage=READY; model.p.can_confirm=true;
    assert(weigh_take(&reading,1,clock_ms,20));
    strcpy(model.p.details,"Spool #42   /   Shelf B3\nEmpty spool   155 g\nRemaining   745 g");
    render("ready"); assert(btn[3].op==ACT_COMMIT);
    assert(!lv_obj_has_state(btn[3].obj,LV_STATE_DISABLED));
    event(3,LV_EVENT_PRESSED); ++model.p.revision; render(NULL);
    event(3,LV_EVENT_RELEASED); event(3,LV_EVENT_CLICKED); assert(calls==1);
    ambiguous=true; render(NULL); assert(lv_obj_has_state(btn[3].obj,LV_STATE_DISABLED));
    ambiguous=false; clock_ms+=WS_SAMPLE_MS+1;
    render("expired"); assert(lv_obj_has_state(btn[3].obj,LV_STATE_DISABLED));
    model.p.stage=RETURN_CHECK; render("return"); assert(!lv_obj_has_state(btn[3].obj,LV_STATE_DISABLED));
    model.p.stage=REVIEW; strcpy(model.p.mic,"r1");
    render("review"); event(5,LV_EVENT_PRESSED); assert(recording);
    event(5,LV_EVENT_INDEV_RESET); assert(cancelled && !recording);
    click(2); render("edit"); assert(page==EDIT);
    click(3); assert(page==ENTRY); model.p.revision++; render(NULL); assert(page==HOME && calls==1);
    model.p.stage=CAMERA; model.p.title[0]=model.p.details[0]=model.p.mic[0]=0;
    model.p.can_capture=model.p.can_recognize=true; render("camera");
#ifdef CONFIG_WS_USB_BENCH
    assert(!lv_obj_has_state(btn[2].obj,LV_STATE_DISABLED));
#else
    assert(lv_obj_has_state(btn[2].obj,LV_STATE_DISABLED));
#endif
    model.pending=true; render("pending");
    assert(btn[3].op==ACT_RETRY && btn[0].op==WIFI); click(0);
    lv_textarea_set_text(input,"lab"); lv_obj_send_event(keyboard,LV_EVENT_READY,NULL);
    lv_obj_send_event(keyboard,LV_EVENT_READY,NULL);
    assert(page==HOME && sent==ACT_CONFIG && calls==2);
    model.pending=false;
    for (int st=IDLE;st<STATE_COUNT;st++) { model.p.stage=(stage_t)st; render(NULL); }
    free(pixels);
    lv_deinit();
    puts("LVGL screens, stale taps, microphone cancel, keyboard, weight gates and receipt lock passed");
}
