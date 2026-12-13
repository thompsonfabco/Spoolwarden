// All protocol state and NVS action receipts have one writer. The USB callbacks
// never call LVGL, the Hub or flash. Only the currently armed capture may publish.
#include "station.h"
#include "usb_devices.h"
#include "usb_policy.h"
#include "board.h"
#include "net.h"
#include "net_policy.h"
#include "audio.h"
#include "preview.h"
#include "update.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "esp_random.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "esp_app_desc.h"
#include "esp_log.h"
#include "nvs_flash.h"
#include <stdlib.h>
#include <stdio.h>
#include <string.h>

typedef struct { size_t len; unsigned w,h; uint8_t bytes[]; } frame_t;
typedef struct { char *out; size_t used, cap; } sink_t;
static QueueHandle_t commands;
static SemaphoreHandle_t mutex;
static portMUX_TYPE weight_lock=portMUX_INITIALIZER_UNLOCKED;
static weigh_t weight;
static view_t v, published;
static uint16_t *preview;
static char *reply;
static char pending_id[WS_ID], last_phrase[WS_ID], grant[WS_ID];
static bool local_test, auto_read, network_started, journal_ok, refresh_snapshot;
static uint32_t sequence, capture_gen, armed_capture, image_serial, session_epoch;
static char bound_hold[WS_ID], bound_confirm[WS_ID];
static uint32_t bound_revision;
static bool blocked(int status) { return status==-2 || status==401 || status==403; }
static bool linked(void) { return net_online() && session_epoch==net_link_epoch(); }
static uint64_t poll_at, capture_until;
static unsigned backoff=1;
static nvs_handle_t store;

uint64_t app_now(void) { return esp_timer_get_time()/1000; }
static void notice(const char *s) { snprintf(v.notice,sizeof v.notice,"%s",s); }
static void publish(void) {
    v.pending=pending_id[0] || !journal_ok;
    snprintf(v.pending_action,sizeof v.pending_action,"%s",pending_id);
    v.paired=network_started && net_paired();
    v.configured=network_started && net_configured();
    v.online=network_started && net_online();
    xSemaphoreTake(mutex,portMAX_DELAY); published=v; xSemaphoreGive(mutex);
}
void app_view(view_t *out,weigh_t *s) {
    xSemaphoreTake(mutex,portMAX_DELAY); *out=published; xSemaphoreGive(mutex);
    portENTER_CRITICAL(&weight_lock); *s=weight; portEXIT_CRITICAL(&weight_lock);
}
void app_preview(uint16_t *dst) {
    xSemaphoreTake(mutex,portMAX_DELAY);
    if (preview) memcpy(dst,preview,PREVIEW_W*PREVIEW_H*2);
    else memset(dst,0,PREVIEW_W*PREVIEW_H*2);
    xSemaphoreGive(mutex);
}
static void set_preview(uint16_t *thumb) {
    xSemaphoreTake(mutex,portMAX_DELAY);
    uint16_t *old=preview;
    preview=thumb; v.image=thumb?++image_serial:0;
    xSemaphoreGive(mutex); free(old);
}
bool app_dispatch(const command_t *req) {
    return commands && xQueueSend(commands,req,0)==pdPASS;
}
void app_scale_report(const uint8_t *data,size_t len) {
    uint64_t now=app_now();
    portENTER_CRITICAL(&weight_lock);
    weigh_read(&weight,data,len,now);
    portEXIT_CRITICAL(&weight_lock);
}
void app_scale_disconnect(void) {
    portENTER_CRITICAL(&weight_lock); weigh_lost(&weight); portEXIT_CRITICAL(&weight_lock);
}
static void tag(const uint8_t *data,size_t n) {
    command_t c={.op=ACT_TAG};
    if (!format_tag(c.text,data,n)) return;
    xSemaphoreTake(mutex,portMAX_DELAY);
    bool changed=published.uid[0] && strcmp(published.uid,c.text);
    xSemaphoreGive(mutex);
    if (changed) {
        portENTER_CRITICAL(&weight_lock); weight.held=false; portEXIT_CRITICAL(&weight_lock);
    }
    if (!app_dispatch(&c)) {
        // Overload is a lost observation. Never authorize an old hold from it.
        portENTER_CRITICAL(&weight_lock); weigh_release(&weight); portEXIT_CRITICAL(&weight_lock);
    }
}
static uint32_t take_capture(void) {
    xSemaphoreTake(mutex,portMAX_DELAY);
    uint32_t id=armed_capture; armed_capture=0;
    xSemaphoreGive(mutex); return id;
}
void app_photo(const uint8_t *jpeg,size_t n,unsigned width,unsigned height) {
    command_t c={.op=ACT_FRAME,.generation=take_capture()};
    if (!c.generation) return;
    if (n<=WS_MAX_PHOTO && n && jpeg) {
        frame_t *f=heap_caps_malloc(sizeof(*f)+n,MALLOC_CAP_SPIRAM);
        if (f) { f->len=n; f->w=width; f->h=height; memcpy(f->bytes,jpeg,n); c.data=f; }
    }
    if (!c.data) strcpy(c.text,"Frame too large or out of memory");
    if (!app_dispatch(&c) && c.data) {
        frame_t *f=c.data; net_erase(f->bytes,f->len); free(f);
    }
}
void app_photo_error(const char *reason) {
    command_t c={.op=ACT_FRAME,.generation=take_capture()};
    snprintf(c.text,sizeof c.text,"%s",reason?reason:"Camera disconnected");
    if (c.generation) app_dispatch(&c);
}
static void stop_capture(void) {
    take_capture();
    if (v.capturing) ws_capture_cancel();
    v.capturing=false; auto_read=false; grant[0]=0;
}
static void invalidate(bool release) {
    ++v.generation;
    bound_hold[0]=bound_confirm[0]=0;
    portENTER_CRITICAL(&weight_lock);
    if (release) weigh_release(&weight);
    weight.held=false;
    portEXIT_CRITICAL(&weight_lock);
    stop_capture(); set_preview(NULL);
    if (v.audio) { audio_stop(); audio_ptt_cancel(); }
    last_phrase[0]=0;
}
static void offline(const char *why) {
    invalidate(v.uid[0]!=0);
    v.active=false; v.legacy=false; refresh_snapshot=false;
    v.uid[0]=v.next[0]=0;
    v.p=(projection_t){.min_g=20};
    notice(why);
}
static bool sink(const void *data,size_t n,void *ctx) {
    sink_t *s=ctx;
    if (n > s->cap-s->used || memchr(data,0,n)) return false;
    memcpy(s->out+s->used,data,n); s->used+=n; s->out[s->used]=0;
    return true;
}
static int exchange(const char *method,const char *path,const char *mime,const void *body,
                    size_t size,const char *more) {
    char headers[512];
    int n=snprintf(headers,sizeof headers,"X-Session: %s\r\n%s",v.p.session,more?more:"");
    if (n<=0 || (size_t)n>=sizeof headers) return -1;
    reply[0]=0;
    sink_t s={reply,0,WS_MAX_JSON};
    return net_request(method,path,mime,body,size,headers,sink,&s,WS_MAX_JSON);
}
static void id_new(char id[WS_ID]) {
    uint8_t bytes[16];
    esp_fill_random(bytes,sizeof bytes);
    bytes[6]=(bytes[6]&15)|64;
    bytes[8]=(bytes[8]&63)|128;
    char *p=id;
    for (int i=0;i<16;i++) {
        if (i==4 || i==6 || i==8 || i==10) *p++='-';
        snprintf(p,3,"%02x",bytes[i]); p+=2;
    }
}
static void retry_later(void) {
    unsigned ms=backoff*1000;
    poll_at=app_now()+500+esp_random()%ms;
    if (backoff<8) backoff*=2;
}
static bool apply(int status,bool opening) {
    projection_t p=v.p;
    if (!linked() && !blocked(status)) status=-1;
    if (status<200 || status>=300 || !ws_project(&p,reply,opening)) {
        const char *reason=status==-2?"Hub certificate changed. Check pairing.":
                (status==401||status==403)?"Hub denied access. Check pairing.":
                status==429?"Hub busy or daily limit reached":
                status==409?"State changed. Refreshing from Hub.":
                status==422?"Hub rejected input. Check the spool.":
                status<0?"Connection lost. Check network.":"Incompatible Hub response";
        if (status==409 || status==422 || status==429) {
            if (status==409) {
                invalidate(false);
                refresh_snapshot=true;
                v.p.can_confirm=false; v.p.can_weigh=false;
                v.p.can_return=false; v.p.can_capture=false; v.p.can_recognize=false;
            }
            notice(reason); retry_later();
        } else {
            offline(reason); retry_later();
            if (blocked(status)) poll_at=UINT64_MAX;
        }
        return false;
    }
    if (opening || strcmp(p.flow,v.p.flow)) {
        invalidate(v.p.stage!=IDLE && v.p.flow[0]!=0);
        if (p.stage==IDLE) v.uid[0]=v.next[0]=0;
    }
    if (v.capturing && !local_test && (p.stage!=CAMERA || strcmp(grant,p.photo))) stop_capture();
    if (p.photo_count<v.p.photo_count || (p.stage==IDLE && !local_test) || p.stage==DONE) set_preview(NULL);
    if (bound_hold[0] && (p.stage!=READY || p.revision!=bound_revision ||
        strcmp(p.hold,bound_hold) || strcmp(p.confirmation,bound_confirm))) {
        bound_hold[0]=bound_confirm[0]=0;
        portENTER_CRITICAL(&weight_lock); weight.held=false; portEXIT_CRITICAL(&weight_lock);
    }
    v.p=p; v.active=true; v.legacy=false; refresh_snapshot=false; v.notice[0]=0;
    backoff=1; poll_at=app_now()+1000;
    return true;
}
static bool journal(const char *id) {
    if (nvs_set_str(store,"action",id)!=ESP_OK || nvs_commit(store)!=ESP_OK) {
        journal_ok=false; notice("Action storage fault. No further writes."); return false;
    }
    snprintf(pending_id,sizeof pending_id,"%s",id);
    return true;
}
static void receipt(int status) {
    char result[160]={0};
    receipt_t state=ws_receipt(reply,pending_id,result,sizeof result);
    if (status<200 || status>=300 || state==RECEIPT_UNKNOWN) {
        notice(blocked(status)?"Access denied. Resolve action at Hub.":"Checking save. Do not submit again.");
        retry_later(); if (blocked(status)) poll_at=UINT64_MAX;
        return;
    }
    if (!journal("")) return;
    offline(result);
    v.p.stage=state==RECEIPT_PARTIAL?PARTIAL:state==RECEIPT_REJECTED?ERROR_STATE:DONE;
    snprintf(v.p.message,sizeof v.p.message,"%s",result);
    poll_at=app_now()+(state==RECEIPT_SAVED?10000:30000);
}
static void check_receipt(void) {
    char path[160];
    snprintf(path,sizeof path,WS_BASE "/actions/%s",pending_id);
    reply[0]=0;
    int status=net_json("GET",path,NULL,reply,WS_MAX_JSON+1);
    receipt(status);
}
// Takes ownership of payload. No mutation ever falls back to a legacy write.
static bool send_event(const char *type,cJSON *payload,bool commit) {
    if (!v.active || !linked() || !payload || pending_id[0] || !journal_ok) { cJSON_Delete(payload); return false; }
    char id[WS_ID]; id_new(id);
    cJSON *env=ws_envelope(&v.p,type,++sequence,id,payload);
    char *body=env?cJSON_PrintUnformatted(env):NULL;
    cJSON_Delete(env);
    if (!body || strlen(body)>WS_MAX_JSON) {
        cJSON_free(body); notice("Control message unavailable"); return false;
    }
    if (commit) {
        uint64_t now=app_now();
        portENTER_CRITICAL(&weight_lock);
        bool valid=v.p.stage==RETURN_CHECK || weigh_valid(&weight,v.generation,now,v.p.min_g);
        portEXIT_CRITICAL(&weight_lock);
        if (!valid || !linked() || board_nfc_ambiguous() || v.next[0] || uxQueueMessagesWaiting(commands)) {
            cJSON_free(body); notice("Check tag, connection and weight. Confirm again."); return false;
        }
    }
    if (commit && !journal(id)) { cJSON_free(body); return false; }
    if (commit) { notice("Checking save"); publish(); }
    int code=exchange("POST",commit?WS_BASE "/actions":WS_BASE "/events",
                      "application/json",body,strlen(body),NULL);
    cJSON_free(body);
    if (commit) { receipt(code); return true; }
    return apply(code,false);
}
static void hello(void) {
    session_epoch=net_link_epoch();
    char hello_body[512],nonce[WS_ID]; id_new(nonce);
    snprintf(hello_body,sizeof hello_body,
        "{\"version\":{\"major\":1,\"minor\":0},\"profile\":\"" WS_BOARD "\","
        "\"subtype\":\"intake-station-p4\",\"firmware\":\"%s\",\"boot_nonce\":\"%s\","
        "\"max_photo_bytes\":%u,\"max_photos\":8,\"audio\":%s,\"microphone\":%s,\"usb\":%s}",
        esp_app_get_description()->version,nonce,WS_MAX_PHOTO,v.audio?"true":"false",
        v.audio && audio_microphone_ready()?"true":"false",
#ifdef CONFIG_WS_USB_BENCH
        "true"
#else
        "false"
#endif
    );
    int code=net_json("POST",WS_BASE "/session",hello_body,reply,WS_MAX_JSON+1);
    if (code==404 || code==405) {
        int old=net_json("GET","/api/station/hello",NULL,reply,WS_MAX_JSON+1);
        if (blocked(old)) { apply(old,true); return; }
        cJSON *identity=old==200?ws_parse_object(reply):NULL;
        bool valid=cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(identity,"ok"));
        cJSON_Delete(identity);
        if (valid && linked()) {
            v.legacy=true; v.active=false;
            notice("Legacy Hub - tag lookup only. Upgrade for intake.");
            poll_at=app_now()+60000; return;
        }
    }
    if (apply(code,true)) sequence=0;
}
static void lookup(const char *uid) {
    if (!strcmp(v.uid,uid) && v.p.stage!=IDLE && v.p.stage!=DONE) return;
    snprintf(v.uid,sizeof v.uid,"%s",uid);
    if (v.active) {
        cJSON *p=cJSON_CreateObject();
        if (!cJSON_AddStringToObject(p,"uid",uid)) { cJSON_Delete(p); return; }
        send_event("nfc",p,false);
    } else if (v.legacy && net_online()) {
        char path[96];
        snprintf(path,sizeof path,"/api/station/tag/%s",uid);
        int code=net_json("GET",path,NULL,reply,WS_MAX_JSON+1);
        if (blocked(code) || !linked()) { apply(code,false); return; }
        cJSON *r=code==200?ws_parse_object(reply):NULL;
        cJSON *lines=cJSON_GetObjectItemCaseSensitive(r,"display");
        v.p=(projection_t){.min_g=20};
        if (!cJSON_IsArray(lines)) notice("Lookup failed. Check Hub.");
        else {
            size_t used=0;
            cJSON *item;
            cJSON_ArrayForEach(item,lines) if (cJSON_IsString(item) && used<sizeof v.p.details-1) {
                int n=snprintf(v.p.details+used,sizeof v.p.details-used,"%s\n",item->valuestring);
                if (n>0) used+=n;
            }
            notice("Read only. This Hub needs the P4 API for intake.");
        }
        cJSON_Delete(r);
    } else notice("Offline tag - scan again after reconnecting");
}
static void start_capture(bool test,bool recognize) {
    if (v.capturing) return;
    if (!test && (!v.p.can_capture || !send_event("capture",cJSON_CreateObject(),false) ||
                  !v.p.photo[0] || v.p.stage!=CAMERA)) return;
    local_test=test; auto_read=recognize;
    snprintf(grant,sizeof grant,"%s",test?"":v.p.photo);
    capture_until=app_now()+(test?5000:v.p.capture_ms);
    xSemaphoreTake(mutex,portMAX_DELAY);
    if (!++capture_gen) ++capture_gen;
    esp_err_t rc=ws_capture();
    if (rc==ESP_OK) armed_capture=capture_gen;
    xSemaphoreGive(mutex);
    v.capturing=rc==ESP_OK;
    if (rc!=ESP_OK) {
        stop_capture(); notice("Camera unavailable. Check USB and mode.");
    } else notice("Capturing label...");
}
static void frame(command_t *c) {
    frame_t *f=c->data;
    if (!v.capturing || c->generation!=capture_gen) return;
    v.capturing=false;
    if (app_now()>capture_until || !f) { notice(f?"Capture timed out":c->text); return; }
    bool test=local_test;
    if (!test && (!v.active || !linked() || strcmp(grant,v.p.photo) || f->len>v.p.max_bytes)) {
        notice("Expired or oversized image. Retake."); return;
    }
    uint16_t *thumb=thumbnail(f->bytes,f->len,f->w,f->h);
    if (!thumb) { notice("Cannot decode image. Retake."); return; }
    set_preview(thumb);
    if (test) {
        snprintf(v.notice,sizeof v.notice,"Local test %ux%u, %u KiB. No upload.",f->w,f->h,(unsigned)(f->len/1024));
        return;
    }
    char hash[65],path[160],extra[384]; uint8_t digest[32];
    if (!net_hash(f->bytes,f->len,digest)) { notice("Cannot verify image"); return; }
    net_hex(digest,hash);
    snprintf(path,sizeof path,WS_BASE "/photos/%s",grant);
    snprintf(extra,sizeof extra,"X-Flow: %s\r\nX-Revision: %lu\r\nX-SHA256: %s\r\n",
             v.p.flow,(unsigned long)v.p.revision,hash);
    notice("Sending label..."); publish();
    unsigned old=v.p.photo_count;
    bool read=auto_read; auto_read=false;
    int code=exchange("PUT",path,"image/jpeg",f->bytes,f->len,extra);
    if (apply(code,false) && v.p.photo_count==old+1 && read && v.p.can_recognize)
        send_event("recognize",cJSON_CreateObject(),false);
}
static void use_weight(bool commit) {
    if (board_nfc_ambiguous() || v.next[0]) { notice("Resolve tag first"); return; }
    if (!v.active || (commit?!v.p.can_confirm:!v.p.can_weigh)) return;
    bool bare=commit && v.p.stage==RETURN_CHECK;
    if (commit && !bare && (v.p.revision!=bound_revision || !bound_hold[0] ||
        strcmp(v.p.hold,bound_hold) || strcmp(v.p.confirmation,bound_confirm))) {
        notice("Review changed. Reweigh."); return;
    }
    cJSON *p=cJSON_CreateObject();
    if (!p) return;
    if (!bare) {
        uint64_t now=app_now();
        portENTER_CRITICAL(&weight_lock);
        bool good=commit?weigh_valid(&weight,v.generation,now,v.p.min_g):
                         weigh_take(&weight,v.generation,now,v.p.min_g);
        weigh_t sample=weight;
        portEXIT_CRITICAL(&weight_lock);
        if (!good) { cJSON_Delete(p); notice("Weight changed or stale. Reweigh."); return; }
        cJSON *proof=ws_proof(&sample,now);
        if (!proof || !cJSON_AddItemToObject(p,"proof",proof)) {
            cJSON_Delete(proof); cJSON_Delete(p); return;
        }
    }
    if (!commit) {
        uint32_t rev=v.p.revision, gen=v.generation;
        bound_hold[0]=bound_confirm[0]=0;
        if (send_event("weigh",p,false) && gen==v.generation && v.p.stage==READY &&
            v.p.can_confirm && v.p.revision>rev && linked()) {
            strcpy(bound_hold,v.p.hold);
            strcpy(bound_confirm,v.p.confirmation);
            bound_revision=v.p.revision;
        } else {
            portENTER_CRITICAL(&weight_lock); weight.held=false; portEXIT_CRITICAL(&weight_lock);
        }
        return;
    }
    if (!cJSON_AddStringToObject(p,"confirmation_id",v.p.confirmation) ||
        (!bare && !cJSON_AddStringToObject(p,"hold_id",v.p.hold))) { cJSON_Delete(p); return; }
    send_event(bare?"confirm_unweighed_return":v.p.checked_out?"confirm_weighed_return":"confirm_save",p,true);
}
static bool say(const void *data,size_t n,void *ctx) {
    // The HTTP transport may split a PCM sample between two callbacks.
    int *odd=ctx;
    const uint8_t *b=data;
    int16_t pcm[512];
    if (uxQueueMessagesWaiting(commands)) return false;
    while (n>0) {
        size_t i=0;
        if (*odd>=0) { pcm[i++]=(int16_t)(*odd|(*b++<<8)); --n; *odd=-1; }
        while (i<512 && n>=2) { pcm[i++]=(int16_t)(b[0]|(b[1]<<8)); b+=2; n-=2; }
        if (n==1) { *odd=*b; n=0; }
        if (!i) break;
        unsigned retry=0;
        esp_err_t err;
        while ((err=audio_play(pcm,i,v.volume))==ESP_ERR_TIMEOUT &&
               retry++<25 && !uxQueueMessagesWaiting(commands)) vTaskDelay(pdMS_TO_TICKS(10));
        if (err!=ESP_OK) return false;
    }
    return true;
}
static void speech(void) {
    if (!v.active || !v.audio || !v.volume || !*v.p.phrase || !strcmp(last_phrase,v.p.phrase)) return;
    strcpy(last_phrase,v.p.phrase);
    char path[128],header[96];
    snprintf(path,sizeof path,WS_BASE "/speech/%s",v.p.phrase);
    snprintf(header,sizeof header,"X-Session: %s\r\n",v.p.session);
    int odd=-1;
    audio_stop();
    int code=net_request("GET",path,NULL,NULL,0,header,say,&odd,320000);
    if (code!=200 || odd!=-1) audio_stop();
    if (blocked(code)) apply(code,false);
}
static void tick(void) {
    uint64_t now=app_now();
    if (v.capturing && now>capture_until) { stop_capture(); notice("Capture expired. Try again."); }
    if ((v.active || v.legacy) && !linked()) {
        offline("Offline - local readings only"); poll_at=0;
    }
    if (!net_online()) return;
    if (now<poll_at || v.capturing || !journal_ok) return;
    poll_at=now+2000;
    if (v.code[0]) {
        int status=net_pair_poll();
        if (status==200 || status==404 || status==410 || blocked(status)) {
            v.code[0]=0;
            notice(status==200?"Paired":"Pairing refused, expired or Hub changed");
            if (status==200) poll_at=0;
        }
    } else if (net_paired()) {
        if (pending_id[0]) { check_receipt(); return; }
        if (!v.active) hello();
        else {
            char path[128];
            snprintf(path,sizeof path,WS_BASE "/events?after=%lu&wait=0",
                     refresh_snapshot?0UL:(unsigned long)v.p.cursor);
            int code=exchange("GET",path,NULL,NULL,0,NULL);
            if (code==409) {
                // A poll conflict means this session or cursor is no longer usable.
                offline("Hub session expired. Reconnecting; scan again.");
                retry_later();
            } else if (code!=204) apply(code,false);
        }
    }
}
static void action(command_t *c) {
    if (c->op==ACT_VOLUME) {
        v.volume=c->number>100?100:c->number;
        if (v.audio && !v.volume) audio_stop();
        return;
    }
    if (c->op==ACT_RETRY) { poll_at=0; backoff=1; return; }
    if (journal_ok && pending_id[0] && c->op==ACT_CONFIG && network_started && !c->text[0]) {
        if (net_configure(c->ssid,c->password,NULL)==ESP_OK) {
            offline("Wi-Fi updated. Recovering previous action."); poll_at=0;
        } else notice("Wi-Fi repair failed. Check credentials.");
        return;
    }
    if (!journal_ok || pending_id[0]) { notice("Resolve previous action at Hub first"); return; }
    if ((v.active || v.legacy) && !linked()) {
        offline("Connection lost. Review again."); poll_at=0;
    }
    if (c->op==ACT_FRAME) { frame(c); return; }
    if (c->op==ACT_TAG) {
        if (*v.code || board_nfc_ambiguous()) return;
        if (v.capturing && local_test) stop_capture();
        if (v.active && v.p.stage!=IDLE && v.p.stage!=DONE && strcmp(c->text,v.uid)) {
            portENTER_CRITICAL(&weight_lock); weight.held=false; portEXIT_CRITICAL(&weight_lock);
            stop_capture();
            memcpy(v.next,c->text,sizeof v.next);
            notice("Discard unsaved work for this tag?");
        } else lookup(c->text);
        return;
    }
    if (c->generation!=v.generation || c->revision!=v.p.revision) {
        notice("State changed. Review again."); return;
    }
    if (v.next[0]) {
        char next[WS_UID_LEN]; memcpy(next,v.next,sizeof next);
        if (c->op==ACT_IGNORE_TAG) { v.next[0]=0; notice("Tag ignored"); }
        if (c->op==ACT_ACCEPT_TAG && !board_nfc_ambiguous()) {
            v.next[0]=0;
            if (send_event("cancel",cJSON_CreateObject(),false) && v.p.stage==IDLE) lookup(next);
        }
        return;
    }
    bool idle=!v.active || v.p.stage==IDLE;
    if (v.capturing && c->op!=ACT_CANCEL) return;
    if (v.code[0] && c->op!=ACT_STOP_PAIR) return;
    switch(c->op) {
    case ACT_CONFIG:
        if (network_started && idle) {
            if (net_configure(c->ssid,c->password,net_paired()?NULL:c->text)==ESP_OK) {
                offline("Wi-Fi settings saved"); poll_at=0;
            } else notice("Check Wi-Fi and HTTPS address");
        }
        break;
    case ACT_PAIR:
        if (network_started && idle && net_online() && !net_paired()) {
            if (net_pair_begin("CrowPanel 5",v.code)==ESP_OK) { notice("Compare code in Hub setup"); poll_at=app_now()+2000; }
            else { v.code[0]=0; notice("Pairing failed. Check Hub address."); }
        } else notice("Connect to Wi-Fi before pairing");
        break;
    case ACT_STOP_PAIR:
        net_pair_cancel(); v.code[0]=0; notice("Pairing canceled"); break;
    case ACT_RESET:
        if (network_started && idle && net_forget()==ESP_OK) offline("Network erased. Revoke old token on Hub.");
        break;
    case ACT_TEST_CAMERA:
        if (idle) start_capture(true,false);
        break;
    case ACT_MODE:
        if (idle && ws_usb_set_resolution(c->number)==ESP_OK) {
            v.mode=c->number; set_preview(NULL); notice("Requested mode changed");
        } else notice("Mode unavailable");
        break;
    case ACT_UPDATE:
        if (v.active && idle && net_online() && c->number==1) {
            stop_capture(); if (v.audio) audio_stop(); notice("Verifying update..."); publish();
            notice(update_install());
        } else notice("Idle, paired P4 Hub required");
        break;
    case ACT_PTT:
        if (v.active && v.audio && c->data && c->number && c->number<=320000 &&
            v.p.mic[0] && !strcmp(v.p.mic,c->text)) {
            char path[128],extra[192];
            snprintf(path,sizeof path,WS_BASE "/speech/%s",v.p.mic);
            snprintf(extra,sizeof extra,"X-Flow: %s\r\nX-Revision: %lu\r\n",
                     v.p.flow,(unsigned long)v.p.revision);
            apply(exchange("PUT",path,"application/octet-stream",c->data,c->number,extra),false);
        }
        break;
    case ACT_CANCEL:
        if (v.capturing && local_test) { stop_capture(); notice("Canceled"); break; }
        invalidate(v.uid[0]!=0);
        if (v.active) send_event("cancel",cJSON_CreateObject(),false);
        else { v.uid[0]=0; v.p=(projection_t){.min_g=20}; v.notice[0]=0; }
        break;
    case ACT_CAPTURE: start_capture(false,false); break;
    case ACT_RECOGNIZE:
        if (!v.p.can_recognize) break;
        if (v.p.photo_count) send_event("recognize",cJSON_CreateObject(),false);
        else start_capture(false,true);
        break;
    case ACT_WEIGH: use_weight(false); break;
    case ACT_RETURN:
        if (v.p.can_return) send_event("return_without_weight",cJSON_CreateObject(),false);
        break;
    case ACT_COMMIT: use_weight(true); break;
    case ACT_CORRECT: {
        if (v.p.stage!=REVIEW) break;
        cJSON *p=cJSON_CreateObject();
        if (cJSON_AddStringToObject(p,"field",c->key) && cJSON_AddStringToObject(p,"value",c->text))
            send_event("correct",p,false);
        else cJSON_Delete(p);
        break;
    }
    case ACT_REMOVE:
        if (v.p.stage==CAMERA && v.p.photo_count) send_event("remove_last",cJSON_CreateObject(),false);
        break;
    case ACT_ACCEPT: case ACT_REJECT:
        if (v.p.stage==REVIEW)
            send_event(c->op==ACT_ACCEPT?"accept":"reject",cJSON_CreateObject(),false);
        break;
    case ACT_PHONE:
        if (v.active) send_event("phone",cJSON_CreateObject(),false);
        break;
    default: break;
    }
}

static void worker(void *arg) {
    network_started=net_init()==ESP_OK;
    if (!network_started) notice("C6 unavailable. Check companion firmware.");
    v.audio=audio_init()==ESP_OK;
    esp_err_t usb=ws_usb_start();
    bool healthy=network_started && board_touch_online() && journal_ok;
#ifdef CONFIG_WS_USB_BENCH
    healthy=healthy && usb==ESP_OK;
#else
    (void)usb;
#endif
    update_boot_result(healthy);
    v.busy=false; publish();
    for (;;) {
        command_t c;
        if (xQueueReceive(commands,&c,pdMS_TO_TICKS(100))==pdPASS) {
            v.busy=true; publish();
            action(&c);
            if (c.op==ACT_PTT && c.data) net_erase(c.data,c.number);
            if (c.op==ACT_FRAME && c.data) {
                frame_t *f=c.data;
                net_erase(f->bytes,f->len);
            }
            free(c.data);
            net_erase(&c,sizeof c);
            v.busy=false;
        } else tick();
        publish();
        if (v.active && linked() && !v.capturing && !pending_id[0] && !uxQueueMessagesWaiting(commands)) speech();
    }
}

esp_err_t app_start(void) {
    commands=xQueueCreate(8,sizeof(command_t));
    mutex=xSemaphoreCreateMutex();
    reply=heap_caps_malloc(WS_MAX_JSON+1,MALLOC_CAP_SPIRAM);
    if (!commands || !mutex || !reply) return ESP_ERR_NO_MEM;
    v=(view_t){.generation=1,.busy=true,.mode=1080,.volume=60,.p.min_g=20};
    esp_err_t err=nvs_open("ws_receipt",NVS_READWRITE,&store);
    if (err==ESP_OK) {
        size_t n=sizeof pending_id;
        err=nvs_get_str(store,"action",pending_id,&n);
        journal_ok=err==ESP_ERR_NVS_NOT_FOUND || (err==ESP_OK && (!pending_id[0] || ws_id(pending_id)));
    }
    if (!journal_ok) notice("Receipt journal fault. Inventory disabled.");
    else if (pending_id[0]) notice("Recovering previous action");
    publish();
    board_nfc_start(tag);
    return xTaskCreate(worker,"station",20480,NULL,4,NULL)==pdPASS?ESP_OK:ESP_ERR_NO_MEM;
}

void app_main(void) {
    // Never erase a damaged partition automatically. It may hold a pending action.
    ESP_ERROR_CHECK(nvs_flash_init());
    ESP_ERROR_CHECK(board_init());
    ESP_ERROR_CHECK(app_start());
    ui_start();
}
