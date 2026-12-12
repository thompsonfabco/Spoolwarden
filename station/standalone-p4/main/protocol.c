#include "protocol.h"
#include <string.h>
#include <stdio.h>
#include <math.h>

#define FIELD(obj,key) cJSON_GetObjectItemCaseSensitive((obj),(key))
static const char *const stages[] = {
    "idle", "lookup", "camera", "recognizing", "review", "weigh", "ready",
    "return_check", "saving", "uncertain", "partial", "done", "phone", "error"
};
const char *ws_stage(stage_t stage) {
    return (unsigned)stage < STATE_COUNT ? stages[stage] : "unknown";
}
bool ws_id(const char *id) {
    if (!id || !id[0] || strlen(id) >= WS_ID) return false;
    return strspn(id, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-") == strlen(id);
}
static bool string_field(cJSON *o, const char *key, char *out, size_t cap, bool id) {
    cJSON *v = FIELD(o,key);
    if (!v || cJSON_IsNull(v)) return true;
    const char *s = cJSON_GetStringValue(v);
    if (!s || strlen(s) >= cap || (id && !ws_id(s))) return false;
    memcpy(out,s,strlen(s)+1);
    return true;
}
static bool natural(cJSON *v, uint32_t max, uint32_t *out) {
    if (!cJSON_IsNumber(v) || !isfinite(v->valuedouble) || v->valuedouble < 0 ||
        v->valuedouble > max || (uint32_t)v->valuedouble != v->valuedouble) return false;
    *out = (uint32_t)v->valuedouble;
    return true;
}
static bool permits(cJSON *o, const char *type) {
    cJSON *v;
    cJSON_ArrayForEach(v, o) if (cJSON_IsString(v) && !strcmp(v->valuestring,type)) return true;
    return false;
}
// Bound recursive stack use and allocation before cJSON materializes the tree.
// Separators limit large arrays as well as wide objects. Leave grammar to cJSON.
static bool within_limits(const char *s) {
    if (!s || strlen(s)>WS_MAX_JSON) return false;
    unsigned depth=0, keys=0, separators=0;
    bool quoted=false;
    for (const char *p=s; *p; ++p) {
        if (*p=='"') {
            quoted=!quoted;
        } else if (quoted) {
            if ((unsigned char)*p < 0x20) return false;
            if (*p!='\\') continue;
            ++p;
            // Embedded NULs would truncate identifiers in the C string API.
            if (!*p || (*p=='u' && (!strncmp(p+1,"0000",4) ||
                    strspn(p+1,"0123456789ABCDEFabcdef")<4))) return false;
        } else if (*p=='{' || *p=='[') {
            if (++depth>12) return false;
        } else if (*p=='}' || *p==']') {
            if (!depth) return false;
            --depth;
        } else if (*p==':' && ++keys>128) return false;
        else if (*p==',' && ++separators>256) return false;
    }
    return !quoted && depth==0;
}
static bool distinct_keys(const cJSON *parent) {
    for (const cJSON *node=parent->child; node; node=node->next) {
        if (cJSON_IsObject(parent)) {
            // Compare decoded keys so escaped aliases count as duplicates.
            for (const cJSON *prior=parent->child; prior!=node; prior=prior->next)
                if (!strcmp(prior->string,node->string)) return false;
        }
        if (node->child && !distinct_keys(node)) return false;
    }
    return true;
}
cJSON *ws_parse_object(const char *json) {
    if (!within_limits(json)) return NULL;
    cJSON *root=cJSON_ParseWithOpts(json,NULL,true);
    if (cJSON_IsObject(root) && distinct_keys(root)) return root;
    cJSON_Delete(root);
    return NULL;
}
// A response is a complete Hub snapshot. Never apply a partially valid projection.
bool ws_project(projection_t *dest, const char *reply, bool opening) {
    if (!dest) return false;
    cJSON *root=ws_parse_object(reply);
    cJSON *o=FIELD(root,"projection"), *actions=FIELD(o,"actions");
    projection_t p={.min_g=20, .max_bytes=2*1024*1024, .capture_ms=5000};
    if (!opening) p.max_bytes=dest->max_bytes;
    uint32_t major;
    bool ok=false;
    const char *stage=cJSON_GetStringValue(FIELD(o,"stage"));
#define GET(obj,k,x,id) string_field(obj,k,p.x,sizeof p.x,id)
    if (!natural(FIELD(FIELD(root,"version"),"major"),1,&major) || major!=1 ||
        !GET(root,"session_id",session,true) || !p.session[0] ||
        !GET(root,"flow_id",flow,true) ||
        !natural(FIELD(root,"revision"),UINT32_MAX,&p.revision) ||
        !natural(FIELD(root,"cursor"),UINT32_MAX,&p.cursor) ||
        !stage || !cJSON_IsArray(actions) || !GET(o,"title",title,false) ||
        !GET(o,"details",details,false) || !GET(o,"message",message,false) ||
        !GET(o,"confirmation_id",confirmation,true) || !GET(o,"hold_id",hold,true) ||
        !GET(o,"photo_id",photo,true) || !GET(o,"phrase_id",phrase,true) ||
        !GET(o,"request_id",mic,true)) goto done;
#undef GET
    cJSON *action;
    cJSON_ArrayForEach(action,actions) if (!cJSON_IsString(action)) goto done;
    if (FIELD(o,"checked_out") && !cJSON_IsBool(FIELD(o,"checked_out"))) goto done;
    while (p.stage < STATE_COUNT && strcmp(stage, stages[p.stage])) ++p.stage;
    if (p.stage==STATE_COUNT || (p.stage!=IDLE && !p.flow[0])) goto done;
    if (!opening && (strcmp(dest->session,p.session) || p.cursor<dest->cursor ||
         (!strcmp(dest->flow,p.flow) && p.revision<dest->revision))) goto done;
    if (FIELD(o,"photo_count") && !natural(FIELD(o,"photo_count"),8,&p.photo_count)) goto done;
    if (FIELD(o,"min_g") && (!natural(FIELD(o,"min_g"),4500,&p.min_g) || !p.min_g)) goto done;
    if (FIELD(o,"capture_ms") && (!natural(FIELD(o,"capture_ms"),10000,&p.capture_ms) || !p.capture_ms)) goto done;
    if (FIELD(root,"max_photo_bytes") && (!natural(FIELD(root,"max_photo_bytes"),WS_MAX_PHOTO,&p.max_bytes)
        || !p.max_bytes || (!opening && p.max_bytes>dest->max_bytes))) goto done;
    p.checked_out=cJSON_IsTrue(FIELD(o,"checked_out"));
    p.can_capture=p.stage==CAMERA && p.photo_count<8 && permits(actions,"capture");
    p.can_recognize=p.stage==CAMERA && permits(actions,"recognize");
    p.can_weigh=(p.stage==WEIGH || p.stage==READY) && permits(actions,"weigh");
    p.can_return=p.stage==WEIGH && p.checked_out && permits(actions,"return_without_weight");
    p.can_confirm=p.confirmation[0] &&
       ((p.stage==READY && p.hold[0] && permits(actions,p.checked_out?"confirm_weighed_return":"confirm_save")) ||
        (p.stage==RETURN_CHECK && p.checked_out && permits(actions,"confirm_unweighed_return")));
    *dest=p; ok=true;
done:
    cJSON_Delete(root);
    return ok;
}

receipt_t ws_receipt(const char *json,const char *action_id,char *message,size_t cap) {
    if (!ws_id(action_id) || (cap && !message)) return RECEIPT_UNKNOWN;
    cJSON *r=ws_parse_object(json);
    const char *id=cJSON_GetStringValue(FIELD(r,"action_id"));
    const char *outcome=cJSON_GetStringValue(FIELD(r,"outcome"));
    receipt_t result=RECEIPT_UNKNOWN;
    uint32_t spool_id=0;
    if (ws_id(id) && !strcmp(id,action_id) && outcome && cJSON_IsTrue(FIELD(r,"durable"))) {
        if (!strcmp(outcome,"rejected")) result=RECEIPT_REJECTED;
        else if (natural(FIELD(r,"spool_id"),INT32_MAX,&spool_id) && spool_id) {
            if (!strcmp(outcome,"committed") || !strcmp(outcome,"effects_pending"))
                result=RECEIPT_SAVED;
            if (!strcmp(outcome,"partial")) result=RECEIPT_PARTIAL;
        }
    }
    if (result!=RECEIPT_UNKNOWN) {
        const char *note=cJSON_GetStringValue(FIELD(r,"message"));
        if (result==RECEIPT_REJECTED) snprintf(message,cap,"Rejected. %s",note?note:"Scan again.");
        else snprintf(message,cap,"Spool #%lu - %s. %s",(unsigned long)spool_id,
             result==RECEIPT_PARTIAL?"link pending":!strcmp(outcome,"effects_pending")?"saved, follow-up pending":"saved",
             note?note:"");
    }
    cJSON_Delete(r);
    return result;
}

cJSON *ws_envelope(const projection_t *p,const char *type,uint32_t seq,const char *action_id,cJSON *body) {
    cJSON *o=cJSON_CreateObject();
    cJSON *v=cJSON_AddObjectToObject(o,"version");
    if (!v || !cJSON_AddNumberToObject(v,"major",1) || !cJSON_AddNumberToObject(v,"minor",0) ||
        !cJSON_AddStringToObject(o,"type",type) || !cJSON_AddStringToObject(o,"session_id",p->session) ||
        !cJSON_AddNumberToObject(o,"sequence",seq) || !cJSON_AddStringToObject(o,"flow_id",p->flow) ||
        !cJSON_AddNumberToObject(o,"revision",p->revision) || !cJSON_AddStringToObject(o,"action_id",action_id) ||
        !cJSON_AddItemToObject(o,"payload",body)) {
        cJSON_Delete(body); cJSON_Delete(o); return NULL;
    }
    return o;
}
cJSON *ws_proof(const weigh_t *s,uint64_t now) {
    cJSON *o=cJSON_CreateObject();
    if (!s->armed || !s->occupied || s->status!=STABLE || now<s->time_ms || now-s->time_ms>WS_SAMPLE_MS ||
        !cJSON_AddNumberToObject(o,"epoch",s->epoch) || !cJSON_AddNumberToObject(o,"placement_id",s->placement) ||
        !cJSON_AddNumberToObject(o,"sample_sequence",s->sequence) ||
        !cJSON_AddNumberToObject(o,"age_ms",now-s->time_ms) || !cJSON_AddNumberToObject(o,"unit",s->unit) ||
        !cJSON_AddNumberToObject(o,"gross_g",nearbyint(s->grams*10)/10.0) ||
        !cJSON_AddStringToObject(o,"status","stable")) { cJSON_Delete(o); return NULL; }
    return o;
}
