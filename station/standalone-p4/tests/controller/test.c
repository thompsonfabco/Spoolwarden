// Drive the firmware controller with real scale reports and protocol parsing.
// Every network call needs a scripted expectation. Unexpected writes fail.
#include "platform.h"
#include "../../main/station.c"

#define FIELD(obj,k) cJSON_GetObjectItemCaseSensitive((obj),(k))
#define STR(obj,k) cJSON_GetStringValue(FIELD(obj,k))
#define NUM(obj,k) cJSON_GetNumberValue(FIELD(obj,k))
#define SESSION WS_BASE "/session"
#define EVENTS WS_BASE "/events"
#define ACTIONS WS_BASE "/actions"
#define VIEW(rev,flow,fields) "{\"version\":{\"major\":1},\"session_id\":\"S\"," \
    "\"revision\":" #rev ",\"cursor\":" #rev ",\"flow_id\":\"" flow "\",\"projection\":{" fields "}}"
#define AUTHORIZED "\"stage\":\"ready\",\"actions\":[\"confirm_save\"],\"hold_id\":\"H\",\"confirmation_id\":\"C\""
static const char idle[] = VIEW(1, "I", "\"stage\":\"idle\",\"actions\":[]");
static const char weighing[] = VIEW(2, "F", "\"stage\":\"weigh\",\"actions\":[\"weigh\"]");
static const char ready[] = VIEW(3, "F", AUTHORIZED);
static const uint8_t empty[] = {3,2,2,0,0,0}, loaded[] = {3,4,2,0,0x84,3};
static bool connected, ambiguous;
static uint32_t epoch;
static unsigned posts;

bool net_online(void) { return connected; }
bool net_paired(void) { return true; }
bool net_configured(void) { return true; }
uint32_t net_link_epoch(void) { return epoch; }
bool board_nfc_ambiguous(void) { return ambiguous; }
void board_nfc_start(void (*cb)(const uint8_t *, size_t)) { assert(cb == tag); }
void audio_stop(void) {}
void audio_ptt_cancel(void) {}
bool audio_microphone_ready(void) { return false; }
void ws_capture_cancel(void) {}
// A forbidden side effect must not quietly succeed in a test.
esp_err_t ws_capture(void) { abort(); }
esp_err_t ws_usb_set_resolution(unsigned h) { abort(); }
uint16_t *thumbnail(const uint8_t *p, size_t n, unsigned w, unsigned h) { abort(); }
const char *update_install(void) { abort(); }
esp_err_t net_pair_begin(const char *name, char code[7]) { abort(); }
int net_pair_poll(void) { abort(); }
void net_pair_cancel(void) { abort(); }
esp_err_t net_configure(const char *ssid, const char *pwd, const char *url) { abort(); }
esp_err_t net_forget(void) { abort(); }

typedef struct {
    const char *method, *path, *type, *response;
    int status;
} request_t;
static request_t expected;
static void expect(const char *method, const char *path, const char *type, int status, const char *response) {
    assert(!expected.path);
    expected = (request_t){method, path, type, response, status};
}
static request_t consume(const char *method, const char *path) {
    assert(connected && expected.path && !strcmp(method, expected.method) && !strcmp(path, expected.path));
    request_t r = expected;
    expected = (request_t){0};
    return r;
}
int net_json(const char *method, const char *path, const char *body, char *out, size_t cap) {
    request_t r = consume(method, path);
    if (!strcmp(path, SESSION)) {
        cJSON *o = cJSON_Parse(body);
        assert(o && !strcmp(STR(o,"profile"), WS_BOARD) && !strcmp(STR(o,"subtype"), "intake-station-p4"));
        assert(cJSON_IsFalse(FIELD(o,"microphone")));
        cJSON_Delete(o);
        if (r.status == 404) expect("GET", "/api/station/hello", NULL, 200, "{\"ok\":true}");
    } else assert(!body && !strcmp(method, "GET"));
    assert(strlen(r.response) < cap);
    strcpy(out, r.response);
    return r.status;
}
int net_request(const char *method, const char *path, const char *mime, const void *body,
                size_t size, const char *headers, net_sink_t emit, void *ctx, size_t cap) {
    request_t r = consume(method, path);
    if (r.type && !strcmp(r.type,"pcm")) {
        assert(!strcmp(method,"PUT") && !strcmp(mime,"application/octet-stream"));
        assert(body && size==3200 && cap==WS_MAX_JSON);
        assert(!strcmp(headers,"X-Session: S\r\nX-Flow: F\r\nX-Revision: 2\r\n"));
        const uint8_t *pcm=body;
        for (size_t i=0;i<size;i++) assert(pcm[i]==(i%2?0:1));
    } else {
    assert(!strcmp(headers,"X-Session: S\r\n") && cap == WS_MAX_JSON);
    if (r.type) {
        assert(body && !strcmp(mime,"application/json") && size == strlen(body));
        cJSON *o = cJSON_Parse(body), *p = FIELD(o,"payload");
        assert(p && !strcmp(STR(o,"type"),r.type) && !strcmp(STR(o,"session_id"),"S"));
        if (!strcmp(r.type,"nfc")) {
            assert(!strcmp(STR(p,"uid"),"0:4:a:ff"));
        } else {
            cJSON *proof = FIELD(p,"proof");
            assert(!strcmp(STR(o,"flow_id"),"F") && proof && NUM(proof,"gross_g") == 900);
            assert(NUM(proof,"epoch") == 1 && NUM(proof,"placement_id") == 1);
            assert(NUM(proof,"sample_sequence") == weight.sequence && NUM(proof,"age_ms") == now_ms - weight.time_ms);
            assert(!strcmp(STR(proof,"status"),"stable"));
        }
        if (!strcmp(path, ACTIONS)) {
            ++posts;
            assert(NUM(o,"revision") == 3 && NUM(o,"sequence") == 3);
            assert(!strcmp(STR(p,"hold_id"),"H") && !strcmp(STR(p,"confirmation_id"),"C"));
            // The opaque ID must have reached durable storage BEFORE the POST.
            assert(strlen(durable) == 36 && !strcmp(durable,STR(o,"action_id")));
            assert(!strcmp(pending_id,durable) && published.pending);
        }
        cJSON_Delete(o);
    } else assert(!body && !size && !strcmp(method,"GET"));
    }
    if (r.response && r.status == 200) {
        size_t n = strlen(r.response);
        assert(emit(r.response,n/2,ctx) && emit(r.response+n/2,n-n/2,ctx));
    }
    return r.status;
}

static void boot(void) {
    assert(!expected.path && queued.op == ACT_NONE);
    free(reply);
    now_ms = 100;
    epoch = 1;
    connected = network_started = true;
    ambiguous = fail_commit = journal_ok = refresh_snapshot = false;
    pending_id[0] = staged[0] = bound_hold[0] = bound_confirm[0] = 0;
    poll_at = sequence = 0;
    backoff = 1;
    weight = (weigh_t){0};
    assert(app_start() == ESP_OK && journal_ok);
    v.busy = false;
}
static void start(int status) {
    assert(!durable[0]);
    posts = writes = 0;
    boot();
    expect("POST", SESSION, NULL, status, status == 200 ? idle : "{}");
    tick();
    assert(!expected.path);
}
static void scan(void) {
    static const uint8_t uid[] = {0,4,10,255};
    publish();
    tag(uid,sizeof uid);
    assert(queued.op == ACT_TAG);
    command_t cmd = queued;
    queued = (command_t){0};
    action(&cmd);
    assert(!expected.path);
}
static void touch(operation_t op) {
    command_t cmd = {.op=op, .generation=v.generation, .revision=v.p.revision};
    action(&cmd);
    assert(!expected.path);
}
static void prepare_save(void) {
    start(200);
    assert(v.active && v.p.stage == IDLE);
    expect("POST", EVENTS, "nfc", 200, weighing);
    scan();
    assert(v.p.can_weigh);
    app_scale_report(empty,sizeof empty);
    now_ms += 10;
    app_scale_report(loaded,sizeof loaded);
    now_ms += 25;
    expect("POST", EVENTS, "weigh", 200, ready);
    touch(ACT_WEIGH);
    assert(v.p.can_confirm && weight.held && !writes && !posts);
}
static void test_recovery(void) {
    prepare_save();
    now_ms += 80;
    app_scale_report(loaded,sizeof loaded); // Confirmation carries the latest sample.
    now_ms += 8;
    expect("POST", ACTIONS, "confirm_save", -1, NULL);
    touch(ACT_COMMIT);
    char id[WS_ID], path[128], result[192];
    strcpy(id,durable);
    snprintf(path,sizeof path,ACTIONS "/%s",id);
    snprintf(result,sizeof result,"{\"action_id\":\"%s\",\"durable\":true,\"outcome\":\"committed\",\"spool_id\":31}",id);
    assert(posts == 1 && writes == 1 && *id);
    touch(ACT_COMMIT);
    touch(ACT_RESET);
    assert(!strcmp(durable,id) && writes == 1);
    boot();
    assert(published.pending && !strcmp(pending_id,id));
    expect("GET", path, NULL, 404, "{}");
    tick();
    assert(!expected.path && !strcmp(pending_id,id));
    now_ms += 10000;
    expect("GET", path, NULL, 200, "{\"action_id\":\"other\",\"durable\":true,\"outcome\":\"rejected\"}");
    tick();
    assert(!expected.path && !strcmp(durable,id));
    now_ms += 10000;
    expect("GET", path, NULL, 200, result);
    tick();
    assert(!expected.path && !*pending_id && !*durable && posts == 1 && writes == 2);
    assert(v.p.stage == DONE && strstr(v.p.message,"31"));
}
static void blocked_save(void) {
    touch(ACT_COMMIT);
    assert(!posts && !writes && !*pending_id && !*durable);
}
static void test_interlocks(void) {
    prepare_save();
    now_ms += WS_SAMPLE_MS + 1;
    blocked_save();
    prepare_save();
    app_scale_disconnect();
    blocked_save();
    prepare_save();
    ambiguous = true;
    blocked_save();
    prepare_save();
    connected = false;
    blocked_save();
    assert(!v.active && !weight.held);
    prepare_save();
    ++epoch; // A quick reconnect can finish between the controller's polls.
    blocked_save();
    assert(!v.active && !weight.held);
    prepare_save();
    now_ms += 1001;
    expect("GET", EVENTS "?after=3&wait=0", NULL, 200, VIEW(4, "F", AUTHORIZED));
    tick();
    assert(!expected.path && v.p.revision == 4 && !weight.held);
    blocked_save();
    prepare_save();
    fail_commit = true;
    touch(ACT_COMMIT);
    assert(!journal_ok && !posts && !*durable && writes == 1);
}
static void test_session_conflict_recovery(void) {
    start(200);
    expect("POST", EVENTS, "nfc", 200, weighing);
    scan();
    app_scale_report(empty,sizeof empty);
    now_ms += 10;
    app_scale_report(loaded,sizeof loaded);
    now_ms += 25;
    expect("POST", EVENTS, "weigh", 409, "{}");
    touch(ACT_WEIGH);
    assert(v.active && !v.p.can_confirm && !v.p.can_weigh && !weight.held);
    blocked_save();
    now_ms += 10000;
    // Even an unchanged Hub revision must restore the authoritative view.
    expect("GET", EVENTS "?after=0&wait=0", NULL, 200, weighing);
    tick();
    assert(!expected.path && v.p.can_weigh && !v.p.can_confirm && !weight.held);
    blocked_save();

    prepare_save();
    now_ms += 1001;
    expect("GET", EVENTS "?after=3&wait=0", NULL, 409, "{}");
    tick();
    assert(!expected.path && !v.active && !weight.held && !v.p.can_confirm);
    blocked_save();
    now_ms += 10000;
    expect("POST", SESSION, NULL, 200,
           "{\"version\":{\"major\":1},\"session_id\":\"new-session\","
           "\"revision\":1,\"cursor\":1,\"flow_id\":\"new-flow\","
           "\"projection\":{\"stage\":\"idle\",\"actions\":[]}}");
    tick();
    assert(!expected.path && v.active && v.p.stage==IDLE);
    assert(!strcmp(v.p.session,"new-session") && !v.uid[0]);
    blocked_save();
}
static void test_microphone_upload(void) {
    start(200);
    v.audio=true;
    expect("POST", EVENTS, "nfc", 200,
           VIEW(2, "F", "\"stage\":\"review\",\"actions\":[\"correct\",\"accept\",\"reject\"],\"request_id\":\"M\""));
    scan();
    uint8_t pcm[3200];
    for (size_t i=0;i<sizeof pcm;i++) pcm[i]=(i%2?0:1);
    command_t cmd={.op=ACT_PTT,.generation=v.generation,.revision=1,.data=pcm,.number=sizeof pcm};
    strcpy(cmd.text,"M");
    action(&cmd); // No HTTP request for a stale revision.
    cmd.revision=2;
    strcpy(cmd.text,"wrong");
    action(&cmd); // No HTTP request for a different recording grant.
    strcpy(cmd.text,"M");
    expect("PUT", WS_BASE "/speech/M", "pcm", 200,
           VIEW(3, "F", "\"stage\":\"review\",\"actions\":[\"correct\",\"accept\",\"reject\"],\"request_id\":\"N\",\"title\":\"Ocean Blue\""));
    action(&cmd);
    assert(!expected.path && v.p.stage==REVIEW && !strcmp(v.p.mic,"N"));
    assert(!strcmp(v.p.title,"Ocean Blue") && !v.p.can_confirm && !posts && !writes);
    action(&cmd); // The consumed grant cannot be uploaded again.
    assert(!posts && !writes);
}
static void test_access(void) {
    start(404);
    assert(v.legacy && !v.active);
    expect("GET", "/api/station/tag/0:4:a:ff", NULL, 200, "{\"display\":[\"PLA\",\"Spool 17\"]}");
    scan();
    assert(strstr(v.p.details,"Spool 17"));
    touch(ACT_WEIGH);
    touch(ACT_RETURN);
    blocked_save();
    const int denied[] = {401,403,-2};
    for (size_t i=0; i<sizeof denied/sizeof denied[0]; ++i) {
        start(denied[i]);
        now_ms += 600000;
        tick();
        assert(!v.active && !v.legacy && poll_at == UINT64_MAX);
    }
}
int main(void) {
    test_recovery();
    test_interlocks();
    test_session_conflict_recovery();
    test_microphone_upload();
    test_access();
    free(reply);
    puts("Station controller confirmation, recovery, interlocks and legacy access passed");
}
