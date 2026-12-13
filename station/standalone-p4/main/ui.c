#include "station.h"
#include "usb_devices.h"
#include "board.h"
#include "audio.h"
#include "net_policy.h"
#include "lvgl.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifndef WS_HOST_SCREEN
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_heap_caps.h"
#endif

// Only this task calls LVGL. Keep widgets alive across projections, including
// when a slow request is in flight. Never reinterpret a tap after a redraw.
enum page { HOME, SETTINGS, TOOLS, RESET, UPDATE, EDIT, DETAIL, ENTRY };
enum local_action { SETTINGS_OPEN=100, BACK, TOOLS_OPEN, RESET_OPEN, UPDATE_OPEN, EDIT_OPEN,
                    DETAIL_OPEN, WIFI, BRIGHT, VOL, RES, TALK, NAME, MATERIAL, VENDOR, TARE };
enum { BG=0x0b1724, CARD=0x142638, EDGE=0x254055, WHITE=0xf5f9fb, MUTED=0xa4bdd0,
       MINT=0x5ae2bd, AMBER=0xffc169, ACCENT=0x97ceff, INK=0x0b2030 };
#define FONT(sz) (&lv_font_montserrat_##sz)
typedef struct {
    lv_obj_t *obj,*label;
    unsigned op, pressed;
    uint32_t rev, gen;
} button_t;
static lv_obj_t *root,*head,*status,*left,*right,*grams,*scale,*stamp,*caption,*title,*body,*note,*image;
static lv_obj_t *entry,*prompt,*input,*keyboard,*detail,*details_box;
static button_t btn[6];
static view_t v;
static weigh_t weight;
static unsigned page, entry_step, brightness=80;
static command_t form;
static bool recording;
static uint64_t recording_start, next_allowed;
static uint32_t recording_gen;
static char recording_id[WS_ID];
static uint16_t *pixels;
static uint32_t image_id;
static lv_image_dsc_t pic;
static char feedback[96];
static uint64_t feedback_until;

static void show(lv_obj_t *o,bool visible) {
    if (visible) lv_obj_remove_flag(o,LV_OBJ_FLAG_HIDDEN);
    else lv_obj_add_flag(o,LV_OBJ_FLAG_HIDDEN);
}
static void at(lv_obj_t *o,int x,int y,int w,int h) {
    lv_obj_set_pos(o,x,y); lv_obj_set_size(o,w,h);
}
static lv_obj_t *box(lv_obj_t *parent,int x,int y,int w,int h,unsigned bg,int radius) {
    lv_obj_t *o=lv_obj_create(parent);
    lv_obj_remove_style_all(o);
    lv_obj_remove_flag(o,LV_OBJ_FLAG_SCROLLABLE);
    at(o,x,y,w,h);
    lv_obj_set_style_radius(o,radius,0);
    lv_obj_set_style_bg_opa(o,LV_OPA_COVER,0);
    lv_obj_set_style_bg_color(o,lv_color_hex(bg),0);
    return o;
}
static lv_obj_t *label(lv_obj_t *parent,int x,int y,int w,int h,const lv_font_t *f,unsigned color) {
    lv_obj_t *o=lv_label_create(parent);
    lv_label_set_text(o,"");
    at(o,x,y,w,h);
    lv_obj_set_style_text_color(o,lv_color_hex(color),0);
    lv_obj_set_style_text_font(o,f,0);
    lv_label_set_long_mode(o,LV_LABEL_LONG_DOT);
    return o;
}
static void text(lv_obj_t *o,const char *s) {
    if (strcmp(lv_label_get_text(o),s)) lv_label_set_text(o,s);
}
static void alert(const char *s) {
    snprintf(feedback,sizeof feedback,"%s",s);
    feedback_until=app_now()+3000;
}
static bool dispatch(command_t *c) {
    if (!app_dispatch(c)) { alert("Busy. Please try again."); return false; }
    next_allowed=app_now()+350;
    return true;
}
static void prompt_entry(void) {
    static const char *const hints[]={"Wi-Fi network name","Wi-Fi password (empty for open Wi-Fi)",
        "Hub address   /   host:port over HTTPS","Edit the reviewed field"};
    text(prompt,entry_step==3?form.key:hints[entry_step]);
    lv_textarea_set_text(input,"");
    lv_textarea_set_password_mode(input,entry_step==1);
    lv_textarea_set_max_length(input,entry_step==0?32:entry_step==1?64:127);
    lv_keyboard_set_mode(keyboard,LV_KEYBOARD_MODE_TEXT_LOWER);
    lv_keyboard_set_textarea(keyboard,input);
    show(entry,true); page=ENTRY;
}
static void end_entry(void) {
    lv_textarea_set_text(input,"");
    lv_keyboard_set_textarea(keyboard,NULL);
    net_erase(&form,sizeof form);
    show(entry,false); page=HOME;
}
static void key(lv_event_t *ev) {
    if (page!=ENTRY) return;
    if (lv_event_get_code(ev)==LV_EVENT_CANCEL) { end_entry(); return; }
    if (lv_event_get_code(ev)!=LV_EVENT_READY) return;
    const char *s=lv_textarea_get_text(input);
    if (entry_step!=1 && !*s) { text(prompt,"Enter a value or cancel"); return; }
    if (entry_step==0) {
        if (strlen(s)>32) { text(prompt,"SSID exceeds 32 bytes"); return; }
        strcpy(form.ssid,s);
    } else if (entry_step==1) {
        if ((*s && strlen(s)<8) || strlen(s)>64) { text(prompt,"Use 8-64 bytes or empty for open Wi-Fi"); return; }
        strcpy(form.password,s);
        if (v.paired || v.pending) {
            if (dispatch(&form)) end_entry();
            return;
        }
    } else {
        if (strlen(s)>=sizeof form.text) { text(prompt,"Value too long"); return; }
        net_origin_t check;
        if (entry_step==2 && !net_parse_origin(s,&check)) { text(prompt,"Use a host name or IP with optional port"); return; }
        strcpy(form.text,s);
        if (dispatch(&form)) end_entry();
        return;
    }
    entry_step++;
    prompt_entry();
}
static void finish_talk(bool cancel) {
    if (!recording) return;
    recording=false;
    if (cancel || app_now()-recording_start>10000 || recording_gen!=v.generation ||
        strcmp(v.p.mic,recording_id)) { audio_ptt_cancel(); alert("Recording discarded"); return; }
    int16_t *buf=malloc(AUDIO_PTT_MAX_SAMPLES*2);
    if (!buf) { audio_ptt_cancel(); alert("No recording space"); return; }
    size_t count=audio_ptt_finish(buf,AUDIO_PTT_MAX_SAMPLES);
    command_t c={.op=ACT_PTT,.data=buf,.number=(unsigned)count*2,.generation=v.generation,.revision=v.p.revision};
    strcpy(c.text,recording_id);
    if (!count || !dispatch(&c)) { net_erase(buf,AUDIO_PTT_MAX_SAMPLES*2); free(buf); }
}
static void tap(lv_event_t *ev) {
    button_t *b=lv_event_get_user_data(ev);
    lv_event_code_t event=lv_event_get_code(ev);
    if (event==LV_EVENT_PRESSED) {
        if (lv_obj_has_state(b->obj,LV_STATE_DISABLED)) { b->pressed=0; return; }
        b->pressed=b->op; b->gen=v.generation; b->rev=v.p.revision;
        if (b->op==TALK && !recording && v.active && v.audio && v.p.mic[0]) {
            audio_stop();
            if (audio_ptt_start()==ESP_OK) {
                recording=true; recording_start=app_now(); recording_gen=b->gen; strcpy(recording_id,v.p.mic);
            } else alert("Microphone unavailable");
        }
        return;
    }
    if (event==LV_EVENT_PRESS_LOST || event==LV_EVENT_INDEV_RESET || event==LV_EVENT_RELEASED) {
        if (b->pressed==TALK) finish_talk(event!=LV_EVENT_RELEASED);
        return;
    }
    if (event!=LV_EVENT_CLICKED || lv_obj_has_state(b->obj,LV_STATE_DISABLED) || !b->op || b->op==TALK || b->pressed!=b->op ||
        b->gen!=v.generation || b->rev!=v.p.revision || app_now()<next_allowed) return;
    command_t c={.generation=b->gen,.revision=b->rev};
    if (recording) { finish_talk(true); return; }
    next_allowed=app_now()+150;
    switch (b->op) {
    case SETTINGS_OPEN: page=SETTINGS; return;
    case TOOLS_OPEN: page=TOOLS; return;
    case DETAIL_OPEN: lv_obj_scroll_to_y(details_box,0,LV_ANIM_OFF); page=DETAIL; return;
    case RESET_OPEN: page=RESET; return;
    case UPDATE_OPEN: page=UPDATE; return;
    case EDIT_OPEN: page=EDIT; return;
    case BACK: page=HOME; return;
    case BRIGHT: brightness=brightness>=100?20:brightness+20; board_backlight(brightness); return;
    case VOL: c.op=ACT_VOLUME; c.number=v.volume>=100?0:v.volume+20; break;
    case RES: c.op=ACT_MODE; c.number=v.mode==1080?720:v.mode==720?480:1080; break;
    case WIFI: case NAME: case MATERIAL: case VENDOR: case TARE:
        form=c;
        if (b->op==WIFI) { form.op=ACT_CONFIG; entry_step=0; }
        else {
            form.op=ACT_CORRECT; entry_step=3;
            strcpy(form.key,b->op==NAME?"name":b->op==VENDOR?"vendor":b->op==TARE?"tare":"material");
        }
        prompt_entry(); return;
    case ACT_UPDATE: c.op=ACT_UPDATE; c.number=1; page=HOME; break;
    default: c.op=(operation_t)b->op;
        if (c.op!=ACT_TEST_CAMERA && c.op!=ACT_CANCEL) page=HOME;
        break;
    }
    dispatch(&c);
}
static void action(unsigned i,unsigned op,const char *name,bool enabled) {
    button_t *b=btn+i;
    if ((v.busy || app_now()<next_allowed) && op<SETTINGS_OPEN) enabled=false;
    bool changed=b->op!=op || strcmp(lv_label_get_text(b->label),name) ||
                 lv_obj_has_state(b->obj,LV_STATE_DISABLED)==enabled;
    if (changed) {
        b->op=op;
        text(b->label,name);
        lv_obj_align(b->label,LV_ALIGN_CENTER,0,0);
        if (enabled) lv_obj_remove_state(b->obj,LV_STATE_DISABLED);
        else lv_obj_add_state(b->obj,LV_STATE_DISABLED);
        const bool primary=i==3 && enabled;
        lv_obj_set_style_bg_color(b->obj,lv_color_hex(primary?MINT:i>=4?0x1b3449:EDGE),0);
        lv_obj_set_style_text_color(b->label,lv_color_hex(!enabled?MUTED:primary?INK:WHITE),0);
        lv_obj_set_style_opa(b->obj,enabled?LV_OPA_COVER:LV_OPA_50,0);
    }
    show(b->obj,op!=0);
}
void ui_init(void) {
    root=lv_screen_active();
    lv_obj_set_style_bg_color(root,lv_color_hex(BG),0);
    lv_obj_remove_flag(root,LV_OBJ_FLAG_SCROLLABLE);
    box(root,20,17,6,26,MINT,2);
    head=label(root,36,16,250,32,FONT(22),WHITE);
    text(head,"Spoolwarden");
    status=label(root,240,19,540,24,FONT(18),MUTED);
    lv_obj_set_style_text_align(status,LV_TEXT_ALIGN_RIGHT,0);
    left=box(root,18,60,300,274,CARD,16);
    right=box(root,330,60,452,274,CARD,16);
    stamp=label(left,20,19,260,28,FONT(18),ACCENT);
    grams=label(left,18,70,268,66,FONT(48),WHITE);
    scale=label(left,20,147,262,72,FONT(18),MINT);
    caption=label(left,20,226,265,32,FONT(18),MUTED);
    title=label(right,20,18,414,47,FONT(32),WHITE);
    body=label(right,20,76,411,129,FONT(18),MUTED);
    lv_obj_set_style_text_line_space(body,4,0);
    note=label(root,22,348,755,53,FONT(18),AMBER);
    details_box=box(root,18,60,764,274,CARD,16);
    lv_obj_add_flag(details_box,LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_scroll_dir(details_box,LV_DIR_VER);
    detail=label(details_box,18,12,724,LV_SIZE_CONTENT,FONT(18),WHITE);
    lv_label_set_long_mode(detail,LV_LABEL_LONG_WRAP);
    show(details_box,false);
    pixels=calloc(PREVIEW_W*PREVIEW_H,sizeof(uint16_t));
    image=lv_image_create(left);
    lv_obj_set_pos(image,22,59);
    pic=(lv_image_dsc_t){.header={.magic=LV_IMAGE_HEADER_MAGIC,.cf=LV_COLOR_FORMAT_RGB565,
            .w=PREVIEW_W,.h=PREVIEW_H,.stride=PREVIEW_W*2},
            .data_size=PREVIEW_W*PREVIEW_H*2,.data=(uint8_t*)pixels};
    show(image,false);
    for (unsigned i=0;i<6;i++) {
        button_t *b=btn+i;
        b->obj=i<4?box(root,18+194*i,404,i==3?182:183,60,EDGE,12):
                    box(right,18+(i-4)*214,211,202,51,EDGE,10);
        lv_obj_add_flag(b->obj,LV_OBJ_FLAG_CLICKABLE);
        lv_obj_set_style_bg_opa(b->obj,LV_OPA_60,LV_STATE_PRESSED);
        b->label=label(b->obj,0,0,i<4?175:192,26,FONT(18),WHITE);
        lv_obj_set_style_text_align(b->label,LV_TEXT_ALIGN_CENTER,0);
        lv_obj_add_event_cb(b->obj,tap,LV_EVENT_ALL,b);
        show(b->obj,false);
    }
    entry=box(root,0,0,800,480,BG,0);
    prompt=label(entry,24,16,752,45,FONT(22),WHITE);
    input=lv_textarea_create(entry); at(input,20,64,760,62);
    lv_textarea_set_one_line(input,true);
    lv_obj_set_style_text_font(input,FONT(22),0);
    lv_textarea_set_password_show_time(input,0);
    keyboard=lv_keyboard_create(entry); lv_obj_set_size(keyboard,800,335);
    lv_obj_set_style_text_font(keyboard,FONT(18),LV_PART_ITEMS);
    lv_obj_add_event_cb(keyboard,key,LV_EVENT_READY,NULL);
    lv_obj_add_event_cb(keyboard,key,LV_EVENT_CANCEL,NULL);
    show(entry,false);
}
void ui_refresh(void) {
    uint32_t old_generation=v.generation;
    stage_t old_stage=v.p.stage;
    bool previously_pending=v.pending;
    app_view(&v,&weight);
    if (v.generation!=old_generation || old_stage!=v.p.stage || previously_pending!=v.pending) {
        feedback_until=0;
        if (page==DETAIL || page==EDIT) page=HOME;
    }
    uint64_t now=app_now();
    if (recording && (now-recording_start>=10000 || !v.active || v.next[0] || v.pending ||
        recording_gen!=v.generation || strcmp(recording_id,v.p.mic))) finish_talk(true);
    if (page==ENTRY && (*v.code || v.next[0] || (entry_step==3 &&
        (form.generation!=v.generation || form.revision!=v.p.revision || v.p.stage!=REVIEW)))) end_entry();
    if (page==ENTRY) return;
    if (*v.code || v.next[0] || v.pending || (page==EDIT && v.p.stage!=REVIEW) ||
       (page!=DETAIL && page!=EDIT && v.active && v.p.stage!=IDLE)) page=HOME;
    char top[96],num[40],desc[896],heading[128],line[192],usb[120],mode[32],vol[28],light[28];
    ws_usb_status(usb,sizeof usb);
    snprintf(top,sizeof top,"%s    /    %s    /    %s",
        !v.online?"Offline":v.active?"Hub online":v.legacy?"Hub read only":v.paired?"Connecting":"Wi-Fi",
        board_nfc_ambiguous()?"Multiple tags":board_nfc_online()?"NFC ready":"NFC offline",
        board_touch_online()?"Touch":"Touch offline");
    text(status,top);
    bool held=weigh_valid(&weight,v.generation,now,v.p.min_g);
    const char *problem=weigh_message(&weight,now,v.p.min_g);
    bool current=weight.time_ms<=now && now-weight.time_ms<=WS_SAMPLE_MS &&
        (weight.status==STABLE || weight.status==ZERO || weight.status==NEGATIVE || weight.status==MOVING);
    if (current && weight.grams>=-4500 && weight.grams<=4500)
        snprintf(num,sizeof num,"%.1f g",weight.grams);
    else strcpy(num,"--");
    bool photo=pixels && v.image && (page==TOOLS || v.p.stage==CAMERA || v.p.stage==REVIEW);
    if (photo && image_id!=v.image) {
        app_preview(pixels); image_id=v.image;
        lv_image_set_src(image,&pic); lv_obj_invalidate(image);
    }
    show(image,photo); show(grams,!photo); show(scale,!photo);
    text(stamp,photo?"LABEL PREVIEW":held?"HELD WEIGHT":"LIVE WEIGHT");
    text(grams,num);
    text(scale,problem?problem:held?"Stable - review gross":"Stable");
    snprintf(mode,sizeof mode,"%up requested",v.mode);
    text(caption,photo?mode:"DYMO M10   /   USB");
    snprintf(line,sizeof line,"%s",recording?"Recording - release to send. Slide away to discard.":
        board_nfc_ambiguous()?"Multiple tags detected. Present one tag at a time.":
        now<feedback_until && !v.pending?feedback:*v.notice?v.notice:v.busy?"Working...":usb);
    snprintf(heading,sizeof heading,"%s",v.p.title);
    snprintf(desc,sizeof desc,"%s%s%s",v.p.message,*v.p.message && *v.p.details?"\n":"",v.p.details);
    struct item { unsigned op; const char *s; bool enable; } items[6]={0};
#define BUTTON(i,op,s,ok) items[i]=(struct item){op,s,ok}
#define WORDS(h,s) do { snprintf(heading,sizeof heading,"%s",h); snprintf(desc,sizeof desc,"%s",s); } while(0)
    bool single=!board_nfc_ambiguous() && !v.next[0];
    bool allow_usb=false;
#ifdef CONFIG_WS_USB_BENCH
    allow_usb=true;
#endif
    show(left,page!=DETAIL); show(right,page!=DETAIL); show(details_box,page==DETAIL);
    if (v.pending) {
        WORDS("Checking save","Waiting for the Hub to confirm the last save. You can check again without sending a second save.");
        if (*v.pending_action) snprintf(desc,sizeof desc,"Waiting for the Hub to confirm the last save.\nAction: %s",v.pending_action);
        BUTTON(0,WIFI,"Repair Wi-Fi",!v.busy);
        BUTTON(3,ACT_RETRY,"Check again",v.online);
    } else if (v.code[0]) {
        WORDS(v.code,"Compare these six digits with the code on the trusted Hub. Approve there only if both match.");
        BUTTON(0,ACT_STOP_PAIR,"Cancel pairing",true);
    } else if (v.next[0]) {
        WORDS("Different tag","Discard unsaved work and switch to this tag?");
        snprintf(line,sizeof line,"New tag   %s",v.next);
        BUTTON(0,ACT_IGNORE_TAG,"Keep current",true);
        BUTTON(3,ACT_ACCEPT_TAG,"Switch tag",!board_nfc_ambiguous());
    } else if (page==DETAIL) {
        snprintf(desc,sizeof desc,"%s\n%s\n%s\n%s",v.p.title,v.p.message,v.p.details,v.uid);
        text(detail,desc); BUTTON(0,BACK,"Back",true);
    } else if (page==SETTINGS) {
        WORDS("Station settings",v.paired?"Paired. Forget the connection before changing Hubs.":"Set Wi-Fi and Hub address, then pair with your local Hub.");
        snprintf(light,sizeof light,"Light %u%%",brightness);
        snprintf(vol,sizeof vol,"Volume %u%%",v.volume);
        BUTTON(0,BACK,"Back",true); BUTTON(1,WIFI,"Network",!v.busy);
        BUTTON(2,v.paired?RESET_OPEN:ACT_PAIR,v.paired?"Forget":"Pair",v.paired || v.online);
        BUTTON(3,TOOLS_OPEN,"Tools",true);
        BUTTON(4,BRIGHT,light,true); BUTTON(5,VOL,vol,v.audio);
    } else if (page==TOOLS) {
        WORDS("Device tools",usb);
        BUTTON(0,BACK,"Home",!v.capturing);
        BUTTON(1,UPDATE_OPEN,"Update",v.active && !v.capturing);
        BUTTON(2,RES,mode,allow_usb && !v.capturing);
        BUTTON(3,v.capturing?ACT_CANCEL:ACT_TEST_CAMERA,v.capturing?"Cancel":"Test camera",allow_usb);
    } else if (page==RESET || page==UPDATE) {
        bool reset=page==RESET;
        WORDS(reset?"Forget station?":"Install update?",reset?
            "This removes local Wi-Fi, the Hub pin and the device token. Revoke the old pairing on the Hub.":
            "Keep power connected during verification and restart. Install the signed test build only on stable power.");
        BUTTON(0,BACK,"Cancel",true);
        BUTTON(3,reset?ACT_RESET:ACT_UPDATE,reset?"Forget":"Install",true);
    } else if (page==EDIT) {
        strcpy(heading,"Choose a field");
        BUTTON(0,BACK,"Back",true); BUTTON(1,VENDOR,"Brand",true);
        BUTTON(2,MATERIAL,"Material",true); BUTTON(3,NAME,"Name",true);
        BUTTON(4,TARE,"Tare (g)",true);
        BUTTON(5,ACT_PHONE,"Use phone",v.active);
    } else if (v.p.stage==IDLE) {
        if (v.uid[0]) {
            strcpy(heading,v.legacy?"Tag lookup":"Scanned tag");
            if (!*desc) snprintf(desc,sizeof desc,"%s\n%s",v.uid,v.online?"Check the Hub for details.":"Scan again after reconnecting.");
            BUTTON(1,DETAIL_OPEN,"Details",true); BUTTON(3,ACT_CANCEL,"Clear",true);
        } else if (!v.configured) {
            WORDS("Set up station","Connect to Wi-Fi and enter your Spoolwarden Hub address. The scale and webcam need a verified USB host connection.");
            BUTTON(3,WIFI,"Set up",!v.busy);
        } else if (!v.paired) {
            WORDS("Pair with Hub",v.online?"Start pairing, then compare the code in Hub setup.":"Waiting for Wi-Fi. Check the network in Settings.");
            BUTTON(3,ACT_PAIR,"Pair",v.online);
        } else {
            WORDS("Scan a spool",v.legacy?"Hold one tag near the NFC pad to look it up. This Hub supports read-only lookup.":v.active?
                "Hold the tag near the reader. Clear the scale before placing the spool.":"Waiting for the Hub. You can still check a local weight or tag.");
            if (!v.active) BUTTON(3,ACT_RETRY,"Reconnect",v.online);
        }
        BUTTON(0,SETTINGS_OPEN,"Settings",true);
    } else {
        static const char *const titles[STATE_COUNT]={"Ready","Looking up tag","Label camera","Reading label",
            "Review label","Weigh spool","Review weight","Return spool?","Saving","Checking save","Link pending",
            "Saved","Continue on phone","Check spool"};
        if (!*heading) strcpy(heading,v.active && v.p.stage==DONE?"Complete":titles[v.p.stage]);
        bool locked=v.p.stage==SAVING || v.p.stage==UNCERTAIN;
        if (!locked) BUTTON(0,ACT_CANCEL,v.p.stage==DONE || v.p.stage==PARTIAL?"Close":"Cancel",true);
        if (*desc) BUTTON(4,DETAIL_OPEN,"Full details",true);
        if (v.p.mic[0] && v.audio && v.active && !locked && !v.capturing) BUTTON(5,TALK,"Hold to talk",true);
        else if (v.active && !v.capturing && (v.p.stage==CAMERA || v.p.stage==REVIEW ||
                 v.p.stage==WEIGH || v.p.stage==READY))
            BUTTON(5,ACT_PHONE,"Use phone",true);
        switch (v.p.stage) {
        case CAMERA:
            snprintf(heading,sizeof heading,"Label photos   %u / 8",(unsigned)v.p.photo_count);
            if (!*desc) snprintf(desc,sizeof desc,"%s\nAdd a photo or choose Recognize to take one and read it.",usb);
            BUTTON(1,ACT_REMOVE,"Remove last",v.p.photo_count && !v.capturing);
            BUTTON(2,ACT_CAPTURE,"Add photo",allow_usb && v.p.can_capture && !v.capturing);
            BUTTON(3,ACT_RECOGNIZE,"Recognize",v.p.can_recognize && !v.capturing &&
                (v.p.photo_count || (allow_usb && v.p.can_capture)));
            break;
        case REVIEW:
            BUTTON(1,ACT_REJECT,"Retake",true); BUTTON(2,EDIT_OPEN,"Edit",true);
            BUTTON(3,ACT_ACCEPT,"Accept",single); break;
        case WEIGH:
            if (v.p.can_return) BUTTON(1,ACT_RETURN,"Skip weight",single);
            BUTTON(3,ACT_WEIGH,"Use weight",v.p.can_weigh && !problem && single); break;
        case READY:
            BUTTON(1,ACT_WEIGH,"Reweigh",v.p.can_weigh && !problem && single);
            BUTTON(3,ACT_COMMIT,v.p.checked_out?"Save & return":"Save",v.p.can_confirm && held && single);
            if (!held) strcpy(line,"Weight no longer held. Check the pan and reweigh.");
            break;
        case RETURN_CHECK:
            strcpy(heading,"Return unweighed?");
            strcpy(line,"Return this spool without changing its weight.");
            BUTTON(3,ACT_COMMIT,"Confirm return",v.p.can_confirm && single); break;
        case ERROR_STATE: case DONE: case PARTIAL:
            if (!v.active) BUTTON(3,ACT_RETRY,"Reconnect",v.online);
            break;
        default: break;
        }
    }
    text(title,heading); text(body,desc); text(note,line);
    for (unsigned i=0;i<6;i++) action(i,items[i].op,items[i].s?items[i].s:"",items[i].enable);
#undef BUTTON
#undef WORDS
}
#ifndef WS_HOST_SCREEN
void ui_start(void) {
    ui_init();
    for (;;) {
        ui_refresh();
        for (int i=0;i<12;i++) {
            lv_timer_handler();
            vTaskDelay(pdMS_TO_TICKS(8));
        }
    }
}
#endif
