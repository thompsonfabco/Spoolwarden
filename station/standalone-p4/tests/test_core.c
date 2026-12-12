#include "protocol.h"
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <string.h>

#define ITEM(o,key) cJSON_GetObjectItemCaseSensitive((o), (key))
#define NUMBER(o,key) cJSON_GetNumberValue(ITEM(o,key))
#define STRING(o,key) cJSON_GetStringValue(ITEM(o,key))

static void test_uid(void)
{
    char uid[WS_UID_LEN];
    const uint8_t a[] = {0, 4, 10, 255};
    const uint8_t b[] = {4, 0xa0, 0, 12, 255, 8, 1};
    uint8_t max[10];
    memset(max, 0xff, sizeof(max));
    assert(format_tag(uid, a, sizeof(a)) && !strcmp(uid, "0:4:a:ff"));
    assert(format_tag(uid, b, sizeof(b)) && !strcmp(uid, "4:a0:0:c:ff:8:1"));
    assert(format_tag(uid, max, sizeof(max)) && !strcmp(uid, "ff:ff:ff:ff:ff:ff:ff:ff:ff:ff"));
    assert(!format_tag(uid, NULL, 4));
    for (size_t i = 0; i <= 11; ++i)
        if (i != 4 && i != 7 && i != 10) assert(!format_tag(uid, max, i));
}

static const uint8_t zero[] = {3, 2, 2, 0, 0, 0};
static const uint8_t load[] = {3, 4, 2, 0, 0x84, 3}; // 900 g

static void test_reports(void)
{
    // Revision 2.0 design fixtures. Each row starts with an empty pan in
    // the same unit. Grams in the proof are normalized to one decimal.
    static const struct {
        uint8_t bytes[6];
        size_t n;
        enum weigh_status status;
        double grams;
        bool eligible;
    } reports[] = {
        {{3,2,2,0,0,0},       6, ZERO, 0, false},
        {{3,4,2,0,0xe8,3},    6, STABLE, 1000, true},
        {{3,4,11,0xff,100,0}, 6, STABLE, 283.5, true},
        {{3,4,2,0xff,0xd2,4}, 6, STABLE, 123.4, true},
        {{3,4,1,0,0x20,0x4e}, 6, STABLE, 20, true},
        {{3,4,3,0xfd,0xe8,3}, 6, STABLE, 1000, true},
        {{3,4,12,0,1,0},      6, STABLE, 453.6, true},
        {{3,4,2,0,0x34,0x12}, 6, STABLE, 4660, false},
        {{3,4,2,0,18,0},      6, STABLE, 18, false},
        {{3,4,2,0,20,0},      6, STABLE, 20, true},
        {{3,4,2,0,0x94,0x11}, 6, STABLE, 4500, true},
        {{3,4,2,0,0x96,0x11}, 6, STABLE, 4502, false},
        {{3,5,2,0,100,0},     6, NEGATIVE, -100, false},
        {{3,3,2,0,100,0},     6, MOVING, 100, false},
        {{3,1,2,0,100,0},     6, FAULT, 100, false},
        {{3,6,2,0,100,0},     6, OVERLOAD, 100, false},
        {{3,7,2,0,100,0},     6, CALIBRATE, 100, false},
        {{3,8,2,0,100,0},     6, REZERO, 100, false},
        {{3,4,0x7f,0,1,0},    6, INVALID, 0, false},
        {{3,4,2,0x80,1,0},    6, INVALID, 0, false},
        {{3,4,2,0x7f,1,0},    6, INVALID, 0, false},
        {{3,4,2,0,1,0},       5, INVALID, 0, false},
        {{2,4,2,0,1,0},       6, INVALID, 0, false},
        {{3,9,2,0,0xe8,3},    6, INVALID, 0, false},
        // A contradictory zero, exponent guard edges, and 19.99 g rounded to 20.
        {{3,2,2,0,1,0},       6, INVALID, 0, false},
        {{3,4,2,0xf9,1,0},    6, INVALID, 0, false},
        {{3,4,2,4,1,0},       6, INVALID, 0, false},
        {{3,4,2,0xfe,0xcf,7}, 6, STABLE, 20, false},
    };
    for (size_t i = 0; i < sizeof(reports)/sizeof(reports[0]); ++i) {
        weigh_t s = {0};
        uint8_t empty[] = {3, 2, reports[i].bytes[2], 0, 0, 0};
        weigh_read(&s, empty, sizeof(empty), 10);
        weigh_read(&s, reports[i].bytes, reports[i].n, 20);
        assert(s.status == reports[i].status);
        if (s.status != INVALID) assert(fabs(round(s.grams * 10) / 10 - reports[i].grams) < 1e-8);
        assert((weigh_message(&s, 30, 20) == NULL) == reports[i].eligible);
        assert(weigh_take(&s, 7, 30, 20) == reports[i].eligible);
        assert(weigh_valid(&s, 7, 30, 20) == reports[i].eligible);
        if (!reports[i].eligible) continue;
        cJSON *proof = ws_proof(&s, 30);
        assert(proof && NUMBER(proof,"gross_g") == reports[i].grams);
        assert(NUMBER(proof,"age_ms") == 10 && NUMBER(proof,"sample_sequence") == 2);
        assert(NUMBER(proof,"epoch") == s.epoch && NUMBER(proof,"placement_id") == 1);
        assert(NUMBER(proof,"unit") == s.unit && !strcmp(STRING(proof,"status"), "stable"));
        cJSON_Delete(proof);
    }
}

static weigh_t held(void)
{
    weigh_t s = {0};
    weigh_read(&s, zero, sizeof(zero), 100);
    assert(s.armed && !s.occupied && !weigh_take(&s, 1, 100, 20));
    weigh_read(&s, load, sizeof(load), 200);
    assert(!weigh_take(&s, 0, 200, 20));
    assert(!weigh_take(&s, 1, 200, 0));
    assert(!weigh_take(&s, 1, 200, NAN));
    assert(weigh_take(&s, 1, 200, 20));
    return s;
}

static void test_placement(void)
{
    weigh_t s = held();
    assert(!weigh_valid(&s, 2, 201, 20)); // Different tag/flow
    assert(!weigh_valid(&s, 1, 201, 901));
    weigh_release(&s);
    assert(!weigh_valid(&s, 1, 201, 20));
    weigh_read(&s, load, sizeof(load), 202);
    assert(!weigh_take(&s, 2, 202, 20)); // Previous placement cannot be reused
    weigh_read(&s, zero, sizeof(zero), 203);
    weigh_read(&s, load, sizeof(load), 204);
    assert(s.placement == 2 && weigh_take(&s, 2, 204, 20));

    uint32_t epoch = s.epoch;
    weigh_lost(&s);
    assert(s.epoch != epoch && !weigh_valid(&s, 2, 205, 20));
    weigh_read(&s, load, sizeof(load), 206);
    assert(!weigh_take(&s, 2, 206, 20) && !ws_proof(&s, 206));
    weigh_read(&s, zero, sizeof(zero), 207);
    weigh_read(&s, load, sizeof(load), 208);
    assert(weigh_take(&s, 2, 208, 20));

    s = held();
    assert(weigh_valid(&s, 1, 3200, 20));
    assert(!weigh_valid(&s, 1, 3201, 20) && !ws_proof(&s, 3201));
    weigh_read(&s, load, sizeof(load), 3201);
    assert(!weigh_valid(&s, 1, 3201, 20)); // Fresh sample cannot revive an expired hold
    s = held();
    for (unsigned t = 3200; t <= 30200; t += 3000)
        weigh_read(&s, load, sizeof(load), t);
    assert(weigh_valid(&s, 1, 30200, 20));
    assert(!weigh_valid(&s, 1, 30201, 20));

    // 0.900 kg and 900 g describe the same load. Unit changes still disarm it.
    s = held();
    const uint8_t kg[] = {3,4,3,0xfd,0x84,3};
    weigh_read(&s, kg, sizeof(kg), 201);
    assert(s.grams == 900 && !s.armed && !weigh_valid(&s, 1, 201, 20));
    assert(!weigh_take(&s, 1, 201, 20));

    static const uint8_t changes[][6] = {
        {3,3,2,0,0x84,3}, {3,4,2,0,0x85,3}, {3,4,11,0,32,0},
        {3,2,2,0,0,0}, {3,6,2,0,0,0}, {3,5,2,0,0,0}
    };
    for (size_t i = 0; i < sizeof(changes)/sizeof(changes[0]); ++i) {
        s = held();
        weigh_read(&s, changes[i], 6, 201);
        assert(!weigh_valid(&s, 1, 201, 20));
        weigh_read(&s, load, sizeof(load), 202);
        assert(!weigh_valid(&s, 1, 202, 20));
    }
    s = held();
    assert(!ws_proof(&s, 199));
    weigh_read(&s, load, sizeof(load), 199);
    assert(!weigh_valid(&s, 1, 200, 20));
    s = held();
    weigh_read(&s, NULL, 6, 201);
    assert(s.status == INVALID && !s.held);
    uint8_t padded[8] = {3,4,2,0,0x84,3,0,0};
    weigh_read(&s, padded, sizeof(padded), 202);
    assert(s.status == INVALID);
}

#define SNAP(session,revision,cursor,extra,fields) \
    "{\"version\":{\"major\":1,\"minor\":0},\"session_id\":\"" session "\",\"flow_id\":\"F_1\"," \
    "\"revision\":" revision ",\"cursor\":" cursor "," extra "\"projection\":{" fields "}}"
#define VIEW(fields) SNAP("S-1","8","12","",fields)
#define IDLE_VIEW "\"stage\":\"idle\",\"actions\":[]"
#define SAVE "\"stage\":\"ready\",\"actions\":[\"confirm_save\"],\"confirmation_id\":\"C\""

static void test_protocol(void)
{
    projection_t p = {0};
    assert(ws_id("X_-45") && !ws_id("a/b") && !ws_id("\r\n") && !ws_id(NULL) && !ws_id(""));
    assert(ws_project(&p, SNAP("S-1","7","11","\"max_photo_bytes\":1024,",
            "\"stage\":\"camera\",\"photo_count\":7,\"actions\":[\"capture\",\"recognize\",\"confirm_save\"]"), true));
    assert(p.can_capture && p.can_recognize && !p.can_confirm && p.max_bytes == 1024);
    assert(ws_project(&p, VIEW("\"stage\":\"camera\",\"photo_count\":8,\"actions\":[\"capture\",\"recognize\"]"), false));
    assert(!p.can_capture && p.can_recognize && p.max_bytes == 1024);

    const char *bad[] = {
        NULL, "", "null", "{", "{}", VIEW(IDLE_VIEW) "garbage",
        SNAP("wrong","8","12","",IDLE_VIEW), SNAP("S-1","7","12","",IDLE_VIEW),
        SNAP("S-1","8","11","",IDLE_VIEW), SNAP("S-1","8","12","\"max_photo_bytes\":1025,",IDLE_VIEW),
        SNAP("S-1","8.5","12","",IDLE_VIEW), SNAP("S-1","8","4294967296","",IDLE_VIEW),
        VIEW("\"stage\":\"unknown\",\"actions\":[]"), VIEW("\"stage\":\"weigh\",\"actions\":{}"),
        VIEW(SAVE ",\"hold_id\":\"H\",\"checked_out\":\"true\""),
        VIEW(SAVE ",\"checked_out\":null"), VIEW(SAVE ",\"checked_out\":0"),
        VIEW("\"stage\":\"weigh\",\"actions\":[\"weigh\",1]"),
        VIEW(SAVE ",\"stage\":\"idle\""), VIEW(SAVE ",\"\\u0073tage\":\"idle\""),
        VIEW(IDLE_VIEW ",\"extension\":[{\"a\":1,\"a\":2}]"),
        VIEW(IDLE_VIEW ",\"extension\":[[[[[[[[[[[0]]]]]]]]]]]"),
        VIEW(IDLE_VIEW ",\"photo_count\":9"), VIEW(IDLE_VIEW ",\"photo_count\":-1"),
        VIEW(IDLE_VIEW ",\"min_g\":0"), VIEW(IDLE_VIEW ",\"min_g\":4501"),
        VIEW(IDLE_VIEW ",\"title\":\"x\\u0000y\""), VIEW(IDLE_VIEW ",\"capture_ms\":0"),
        VIEW(IDLE_VIEW ",\"title\":\"x\\u0xyz\""), VIEW(IDLE_VIEW ",\"title\":\"a\nb\""),
        VIEW(IDLE_VIEW ",\"photo_id\":\"../hack\""), VIEW(IDLE_VIEW ",\"request_id\":false"),
        "{\"version\":{\"major\":2},\"session_id\":\"S-1\",\"revision\":8,\"cursor\":12,\"projection\":{" IDLE_VIEW "}}",
        "{\"version\":{\"major\":1},\"session_id\":\"S-1\",\"revision\":8,\"cursor\":12,\"projection\":{" SAVE "}}"
    };
    unsigned char before[sizeof(p)];
    memcpy(before, &p, sizeof(p));
    for (size_t i = 0; i < sizeof(bad)/sizeof(bad[0]); ++i) {
        assert(!ws_project(&p, bad[i], false));
        assert(memcmp(before, &p, sizeof(p)) == 0);
    }
    // Unknown fields and actions survive the limits. Delimiters inside
    // strings and escaped backslashes must not change depth or create NUL.
    assert(ws_project(&p, VIEW("\"stage\":\"weigh\",\"actions\":[\"weigh\",\"future_action\"],"
                               "\"extension\":[[[[[[[[[[0]]]]]]]]]],"
                               "\"title\":\"escaped \\\" [[{{{{{{{{{{{{{{{{ \\\\u0000\""), true));
    assert(p.can_weigh && strstr(p.title, "\\u0000"));
    assert(ws_project(&p, VIEW(SAVE), true) && !p.can_confirm); // Missing hold
    assert(ws_project(&p, VIEW(SAVE ",\"hold_id\":\"H\""), true) && p.can_confirm);
    assert(ws_project(&p, VIEW(SAVE ",\"hold_id\":\"H\",\"checked_out\":true"), true) && !p.can_confirm);
    assert(ws_project(&p, VIEW("\"stage\":\"return_check\",\"checked_out\":true,"
                               "\"actions\":[\"confirm_unweighed_return\"],\"confirmation_id\":\"C\""), true));
    assert(p.can_confirm && !p.hold[0] && !p.can_weigh);
    assert(ws_project(&p, VIEW("\"stage\":\"weigh\",\"actions\":[\"weigh\",\"return_without_weight\"],"
                               "\"checked_out\":true"), true));
    assert(p.can_weigh && p.can_return && !p.can_confirm && !strcmp(ws_stage(p.stage), "weigh"));

    cJSON *payload = cJSON_CreateObject();
    weigh_t s = held();
    assert(payload && cJSON_AddItemToObject(payload, "proof", ws_proof(&s, 205)));
    cJSON *event = ws_envelope(&p, "weigh", 9, "A-1", payload);
    assert(event && ITEM(event,"payload") == payload && NUMBER(event,"revision") == 8);
    assert(!strcmp(STRING(event,"session_id"), "S-1") && !strcmp(STRING(event,"flow_id"), "F_1"));
    assert(!strcmp(STRING(event,"action_id"), "A-1") && NUMBER(event,"sequence") == 9);
    assert(!strcmp(STRING(event,"type"), "weigh") && NUMBER(ITEM(event,"version"),"major") == 1);
    cJSON_Delete(event);
}

static void test_json_limits(void)
{
    assert(!ws_parse_object("[]") && !ws_parse_object("true"));
    assert(!ws_parse_object("{\"broken\":\"\\"));
    assert(!ws_parse_object("{\"x\":\"unterminated}"));
    assert(!ws_parse_object("{\"extra\":{\"k\":1,\"\\u006b\":2}}"));
    projection_t p = {0};
    char doc[WS_MAX_JSON+2];
    const char prefix[] = VIEW(IDLE_VIEW);
    const size_t start = sizeof(prefix)-2; // Keep projection, reopen root
    memcpy(doc, prefix, start);
    size_t used = start;
    for (unsigned i=0; i<128; ++i)
        used += (size_t)snprintf(doc+used, sizeof(doc)-used, ",\"k%u\":%u", i, i);
    assert(used < sizeof(doc)-2);
    strcpy(doc+used, "}");
    assert(!ws_project(&p, doc, true));
    strcpy(doc+start, ",\"extra\":[0");
    used = strlen(doc);
    for (unsigned i=0; i<256; ++i) {
        doc[used++] = ',';
        doc[used++] = '0';
    }
    strcpy(doc+used, "]}");
    assert(!ws_project(&p, doc, true));
    strcpy(doc, prefix);
    memset(doc+strlen(prefix), ' ', sizeof(doc)-strlen(prefix)-1);
    doc[sizeof(doc)-1] = '\0';
    assert(!ws_project(&p, doc, true));
    doc[WS_MAX_JSON] = '\0';
    assert(ws_project(&p, doc, true));
}

static void test_receipts(void)
{
    char message[96], replay[96];
    const char *saved = "{\"action_id\":\"A\",\"outcome\":\"committed\",\"durable\":true,\"spool_id\":6}";
    assert(ws_receipt(NULL, "A", message, sizeof(message)) == RECEIPT_UNKNOWN);
    assert(ws_receipt(saved, "B", message, sizeof(message)) == RECEIPT_UNKNOWN);
    assert(ws_receipt(saved, "A", message, sizeof(message)) == RECEIPT_SAVED);
    assert(ws_receipt(saved, "A", replay, sizeof(replay)) == RECEIPT_SAVED);
    assert(!strcmp(message, replay) && strstr(message, "6"));
    static const struct { const char *fields; receipt_t expected; } cases[] = {
        {"\"outcome\":\"partial\",\"spool_id\":9,\"durable\":true", RECEIPT_PARTIAL},
        {"\"outcome\":\"rejected\",\"durable\":true", RECEIPT_REJECTED},
        {"\"outcome\":\"effects_pending\",\"spool_id\":7,\"durable\":true", RECEIPT_SAVED},
        {"\"outcome\":\"committed\",\"spool_id\":1,\"durable\":false", RECEIPT_UNKNOWN},
        {"\"outcome\":\"committed\",\"spool_id\":1,\"durable\":true,\"durable\":false", RECEIPT_UNKNOWN},
        {"\"outcome\":\"rejected\",\"outcome\":\"pending\",\"durable\":true", RECEIPT_UNKNOWN},
        {"\"outcome\":\"rejected\",\"action_id\":\"B\",\"durable\":true", RECEIPT_UNKNOWN},
        {"\"outcome\":\"committed\",\"spool_id\":0,\"durable\":true", RECEIPT_UNKNOWN},
        {"\"outcome\":\"committed\",\"spool_id\":\"3\",\"durable\":true", RECEIPT_UNKNOWN},
        {"\"outcome\":\"committed\",\"durable\":true", RECEIPT_UNKNOWN},
        {"\"outcome\":\"rejected\",\"durable\":1", RECEIPT_UNKNOWN},
        {"\"outcome\":\"processing\",\"durable\":true", RECEIPT_UNKNOWN},
    };
    for (size_t i = 0; i < sizeof(cases)/sizeof(cases[0]); ++i) {
        char reply[160];
        snprintf(reply, sizeof(reply), "{\"action_id\":\"A\",%s}", cases[i].fields);
        assert(ws_receipt(reply, "A", message, sizeof(message)) == cases[i].expected);
    }
}

int main(void)
{
    test_uid();
    test_reports();
    test_placement();
    test_protocol();
    test_json_limits();
    test_receipts();
    puts("Weight, UID and Hub protocol tests passed");
    return 0;
}
