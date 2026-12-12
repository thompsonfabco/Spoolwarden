// Host-side (PlatformIO native) tests for the reader's pure logic: reader API
// parsing, knob/menu state, saved-choice recovery
// and the marquee used for long labels.  Run: pio test -e native
#include <unity.h>
#include <cstring>
#include <string>
#include <vector>

#include "reader_api.h"
#include "menu.h"
#include "settings.h"
#include "hub_address.h"
#include "ota_digest.h"

using namespace reader;

void setUp() {}
void tearDown() {}

// ---- printers list ------------------------------------------------------------

void test_parse_printers_basic() {
  std::vector<PrinterEntry> p;
  TEST_ASSERT_TRUE(parsePrinters(
      R"([{"id":"h2d","name":"H2D","say":"h two d"},{"id":"x1c","name":"X1 Carbon","say":["x","one","carbon"]}])",
      p));
  TEST_ASSERT_EQUAL(2, (int)p.size());
  TEST_ASSERT_EQUAL_STRING("h2d", p[0].id.c_str());
  TEST_ASSERT_EQUAL_STRING("H2D", p[0].name.c_str());
}

void test_parse_printers_tolerant() {
  std::vector<PrinterEntry> p;
  // numeric id, missing name/say, junk entries skipped, extra fields ignored
  TEST_ASSERT_TRUE(parsePrinters(R"([{"id":7,"extra":1},{"name":"no id"},5,{"id":"","name":"x"}])", p));
  TEST_ASSERT_EQUAL(1, (int)p.size());
  TEST_ASSERT_EQUAL_STRING("7", p[0].id.c_str());
  TEST_ASSERT_EQUAL_STRING("7", p[0].name.c_str());  // name falls back to the id
}

void test_parse_printers_rejects_bad_json() {
  std::vector<PrinterEntry> p;
  p.push_back({"keep", "Keep"});
  TEST_ASSERT_FALSE(parsePrinters("not json", p));
  TEST_ASSERT_FALSE(parsePrinters(R"({"id":"obj, not list"})", p));
  TEST_ASSERT_EQUAL(1, (int)p.size());  // untouched on failure (last good list stays)
  TEST_ASSERT_EQUAL_STRING("keep", p[0].id.c_str());
}

void test_parse_printers_empty_list() {
  std::vector<PrinterEntry> p;
  p.push_back({"old", "Old"});
  TEST_ASSERT_TRUE(parsePrinters("[]", p));
  TEST_ASSERT_EQUAL(0, (int)p.size());
}

void test_parse_printers_caps_count() {
  std::string j = "[";
  for (int i = 0; i < MAX_PRINTERS + 5; i++) {
    if (i) j += ",";
    j += "{\"id\":\"p" + std::to_string(i) + "\"}";
  }
  j += "]";
  std::vector<PrinterEntry> p;
  TEST_ASSERT_TRUE(parsePrinters(j.c_str(), p));
  TEST_ASSERT_EQUAL(MAX_PRINTERS, (int)p.size());
}

// ---- slots list ---------------------------------------------------------------

void test_parse_slots_full() {
  std::vector<SlotEntry> s;
  TEST_ASSERT_TRUE(parseSlots(R"([
    {"label":"A1","say":["a","1"],"kind":"ams","present":true,"type":"PLA","spool":{"id":12,"name":"Polymaker Grey"}},
    {"label":"A2","say":"a 2","kind":"ams","present":false,"type":null,"spool":null},
    {"label":"HT-B","say":["h","t","b"],"kind":"ams_ht","present":null,"type":"PETG","spool":null},
    {"label":"Ext-L","say":["external","left"],"kind":"external","type":"","spool":"Spool 9"},
    {"label":"A3","present":true,"type":"","spool":44}
  ])", s));
  TEST_ASSERT_EQUAL(5, (int)s.size());
  TEST_ASSERT_EQUAL_STRING("A1", s[0].label.c_str());
  TEST_ASSERT_EQUAL(PRESENT_YES, s[0].present);
  TEST_ASSERT_EQUAL_STRING("PLA", s[0].type.c_str());
  TEST_ASSERT_EQUAL_STRING("Polymaker Grey", s[0].spool.c_str());
  TEST_ASSERT_EQUAL(PRESENT_NO, s[1].present);
  TEST_ASSERT_EQUAL(PRESENT_UNKNOWN, s[2].present);
  TEST_ASSERT_EQUAL(PRESENT_UNKNOWN, s[3].present);   // missing -> unknown
  TEST_ASSERT_EQUAL_STRING("Spool 9", s[3].spool.c_str());
  TEST_ASSERT_EQUAL_STRING("#44", s[4].spool.c_str());  // bare id
}

void test_parse_slots_spool_without_name_uses_id() {
  std::vector<SlotEntry> s;
  TEST_ASSERT_TRUE(parseSlots(R"([{"label":"A1","spool":{"id":5}}])", s));
  TEST_ASSERT_EQUAL_STRING("#5", s[0].spool.c_str());
}

void test_parse_slots_skips_unlabelled_and_rejects_bad() {
  std::vector<SlotEntry> s;
  TEST_ASSERT_TRUE(parseSlots(R"([{"say":"x"},{"label":""},{"label":"B4"}])", s));
  TEST_ASSERT_EQUAL(1, (int)s.size());
  TEST_ASSERT_EQUAL_STRING("B4", s[0].label.c_str());
  TEST_ASSERT_FALSE(parseSlots("[{", s));
  TEST_ASSERT_EQUAL(1, (int)s.size());
}

void test_parse_slots_sixteen_units() {
  // 16 AMS units x 4 + 8 HT + 2 externals = 74 slots: all kept, in order
  std::string j = "[";
  int n = 0;
  for (int u = 0; u < 16; u++)
    for (int t = 1; t <= 4; t++) {
      if (n++) j += ",";
      j += std::string("{\"label\":\"") + char('A' + u) + std::to_string(t) + "\"}";
    }
  for (int h = 0; h < 8; h++) j += std::string(",{\"label\":\"HT-") + char('A' + h) + "\"}";
  j += R"(,{"label":"Ext-L"},{"label":"Ext-R"}])";
  std::vector<SlotEntry> s;
  TEST_ASSERT_TRUE(parseSlots(j.c_str(), s));
  TEST_ASSERT_EQUAL(74, (int)s.size());
  TEST_ASSERT_EQUAL_STRING("A1", s[0].label.c_str());
  TEST_ASSERT_EQUAL_STRING("P4", s[63].label.c_str());
  TEST_ASSERT_EQUAL_STRING("HT-H", s[71].label.c_str());
  TEST_ASSERT_EQUAL_STRING("Ext-R", s[73].label.c_str());
}

void test_parse_slots_caps_count() {
  std::string j = "[";
  for (int i = 0; i < MAX_SLOTS + 1; i++) {
    if (i) j += ",";
    j += "{\"label\":\"S" + std::to_string(i) + "\"}";
  }
  j += "]";
  std::vector<SlotEntry> s;
  TEST_ASSERT_TRUE(parseSlots(j.c_str(), s));
  TEST_ASSERT_EQUAL(128, (int)s.size());   // the cap the server's cap_slots relies on
  TEST_ASSERT_EQUAL_STRING("S127", s[127].label.c_str());
}

void test_slot_contents() {
  SlotEntry e;
  e.label = "A1";
  e.present = PRESENT_NO;
  TEST_ASSERT_EQUAL_STRING("empty", slotContents(e).c_str());
  e.present = PRESENT_YES;
  TEST_ASSERT_EQUAL_STRING("loaded, not set", slotContents(e).c_str());
  e.type = "PLA";
  TEST_ASSERT_EQUAL_STRING("PLA (no spool)", slotContents(e).c_str());
  e.spool = "Sunlu Grey";
  TEST_ASSERT_EQUAL_STRING("PLA Sunlu Grey", slotContents(e).c_str());
  e.type = "";
  TEST_ASSERT_EQUAL_STRING("Sunlu Grey", slotContents(e).c_str());
  SlotEntry u;
  u.present = PRESENT_UNKNOWN;
  TEST_ASSERT_EQUAL_STRING("?", slotContents(u).c_str());
  // the slot reads "empty" even with a remembered spool: the printer says nothing is there
  e.present = PRESENT_NO;
  TEST_ASSERT_EQUAL_STRING("empty", slotContents(e).c_str());
}

// ---- scan --------------------------------------------------------------------

void test_scan_body() {
  std::string b = scanBody("4:c7:96:11:9:22:89", "h2d", "HT-B");
  TEST_ASSERT_EQUAL_STRING(
      R"({"uid":"4:c7:96:11:9:22:89","printer":"h2d","slot":"HT-B"})", b.c_str());
  std::string q = scanBody("a\"b", "p", "s");
  TEST_ASSERT_EQUAL_STRING(R"({"uid":"a\"b","printer":"p","slot":"s"})", q.c_str());
}

void test_scan_statuses() {
  struct { const char* s; ScanStatus st; Feedback fb; } cases[] = {
      {"set", SCAN_SET, FB_OK},
      {"queued", SCAN_QUEUED, FB_QUEUED},
      {"unknown_tag", SCAN_UNKNOWN_TAG, FB_UNKNOWN},
      {"unknown_spool", SCAN_UNKNOWN_SPOOL, FB_UNKNOWN},
      {"archived_spool", SCAN_ARCHIVED_SPOOL, FB_UNKNOWN},
      {"no_preset", SCAN_NO_PRESET, FB_ERROR},
      {"offline", SCAN_OFFLINE, FB_ERROR},
      {"error", SCAN_ERROR, FB_ERROR},
  };
  for (auto& c : cases) {
    std::string body = std::string(R"({"status":")") + c.s + R"(","message":"m1","filament":"PLA Grey"})";
    ScanResult r = parseScanResult(200, body.c_str());
    TEST_ASSERT_EQUAL_MESSAGE(c.st, r.status, c.s);
    TEST_ASSERT_EQUAL_MESSAGE(c.fb, feedbackFor(r.status), c.s);
    TEST_ASSERT_EQUAL_STRING("m1", r.message.c_str());
    TEST_ASSERT_EQUAL_STRING("PLA Grey", r.filament.c_str());
    TEST_ASSERT_TRUE(strlen(headline(r.status)) > 0);
  }
}

void test_scan_status_on_error_codes() {
  // a status in a non-2xx body still counts (e.g. 404 + unknown_tag)
  ScanResult r = parseScanResult(404, R"({"status":"unknown_tag","message":"no spool has this tag"})");
  TEST_ASSERT_EQUAL(SCAN_UNKNOWN_TAG, r.status);
  // but "set" only counts with 2xx
  r = parseScanResult(500, R"({"status":"set"})");
  TEST_ASSERT_EQUAL(SCAN_ERROR, r.status);
  r = parseScanResult(-1, "");
  TEST_ASSERT_EQUAL(SCAN_UNREACHABLE, r.status);
  TEST_ASSERT_EQUAL(FB_ERROR, feedbackFor(r.status));
  r = parseScanResult(401, "");
  TEST_ASSERT_EQUAL(SCAN_ERROR, r.status);
  TEST_ASSERT_EQUAL_STRING("HTTP 401", r.message.c_str());
  r = parseScanResult(200, R"({"status":"brand_new_status","message":"hi"})");
  TEST_ASSERT_EQUAL(SCAN_ERROR, r.status);
  TEST_ASSERT_EQUAL_STRING("hi", r.message.c_str());
  r = parseScanResult(200, "garbage");
  TEST_ASSERT_EQUAL(SCAN_ERROR, r.status);
}

void test_url_encode() {
  TEST_ASSERT_EQUAL_STRING("h2d", urlEncode("h2d").c_str());
  TEST_ASSERT_EQUAL_STRING("my%20printer%2F1", urlEncode("my printer/1").c_str());
  TEST_ASSERT_EQUAL_STRING("a-b_c.d~e", urlEncode("a-b_c.d~e").c_str());
}

void test_join_url() {
  TEST_ASSERT_EQUAL_STRING("https://h/filament/reader/printers",
                           joinUrl("https://h/filament/reader", "printers").c_str());
  TEST_ASSERT_EQUAL_STRING("https://h/filament/reader/printers",
                           joinUrl("https://h/filament/reader/", "/printers").c_str());
}

// ---- button --------------------------------------------------------------------

static std::vector<BtnEvent> press(Button& b, uint32_t start, uint32_t heldMs) {
  std::vector<BtnEvent> ev;
  for (uint32_t t = start; t <= start + heldMs; t += 10) {
    BtnEvent e = b.update(true, t);
    if (e != BTN_NONE) ev.push_back(e);
  }
  for (uint32_t t = start + heldMs + 10; t <= start + heldMs + 100; t += 10) {
    BtnEvent e = b.update(false, t);
    if (e != BTN_NONE) ev.push_back(e);
  }
  return ev;
}

void test_button_short() {
  Button b;
  auto ev = press(b, 1000, 200);
  TEST_ASSERT_EQUAL(1, (int)ev.size());
  TEST_ASSERT_EQUAL(BTN_SHORT, ev[0]);
}

void test_button_hold_menu() {
  Button b;
  auto ev = press(b, 1000, 1500);
  TEST_ASSERT_EQUAL(2, (int)ev.size());
  TEST_ASSERT_EQUAL(BTN_CUE, ev[0]);       // 1 s reached: tick so the user can let go
  TEST_ASSERT_EQUAL(BTN_MENU, ev[1]);      // released between 1 and 4 s
}

void test_button_hold_ota() {
  Button b;
  auto ev = press(b, 1000, 5000);
  TEST_ASSERT_EQUAL(2, (int)ev.size());
  TEST_ASSERT_EQUAL(BTN_CUE, ev[0]);
  TEST_ASSERT_EQUAL(BTN_OTA, ev[1]);       // fires at 4 s while held; release adds nothing
}

void test_button_debounce() {
  Button b;
  // chatter shorter than the debounce window does nothing
  TEST_ASSERT_EQUAL(BTN_NONE, b.update(true, 1000));
  TEST_ASSERT_EQUAL(BTN_NONE, b.update(false, 1005));
  TEST_ASSERT_EQUAL(BTN_NONE, b.update(true, 1010));
  auto ev = press(b, 1020, 150);
  TEST_ASSERT_EQUAL(1, (int)ev.size());
  TEST_ASSERT_EQUAL(BTN_SHORT, ev[0]);
}

// ---- menu ------------------------------------------------------------------------

void test_menu_rotate_slots_wraps() {
  Menu m;
  TEST_ASSERT_EQUAL(ACT_SLOT_MOVED, m.rotate(1, 3, 4));
  TEST_ASSERT_EQUAL(1, m.slot);
  m.rotate(-3, 3, 4);
  TEST_ASSERT_EQUAL(2, m.slot);  // (1-3) mod 4
  m.rotate(9, 3, 4);
  TEST_ASSERT_EQUAL(3, m.slot);
  TEST_ASSERT_EQUAL(ACT_NONE, m.rotate(0, 3, 4));
  m.slot = 0;
  TEST_ASSERT_EQUAL(ACT_NONE, m.rotate(1, 3, 0));  // no slots: nothing to move
  TEST_ASSERT_EQUAL(0, m.slot);
}

void test_menu_short_press_resends() {
  Menu m;
  TEST_ASSERT_EQUAL(ACT_RESEND, m.button(BTN_SHORT, 2));
  TEST_ASSERT_EQUAL(MODE_SLOTS, m.mode);
}

void test_menu_printer_list_pick() {
  Menu m;
  m.printer = 1;
  m.slot = 2;
  TEST_ASSERT_EQUAL(ACT_OPEN_LIST, m.button(BTN_MENU, 3));
  TEST_ASSERT_EQUAL(MODE_PRINTERS, m.mode);
  TEST_ASSERT_EQUAL(1, m.cursor);              // starts on the current printer
  TEST_ASSERT_EQUAL(ACT_CURSOR_MOVED, m.rotate(1, 3, 4));
  TEST_ASSERT_EQUAL(2, m.cursor);
  TEST_ASSERT_EQUAL(2, m.slot);                // the slot is untouched while browsing
  m.rotate(1, 3, 4);
  TEST_ASSERT_EQUAL(0, m.cursor);              // wraps
  TEST_ASSERT_EQUAL(ACT_PICK_PRINTER, m.button(BTN_SHORT, 3));
  TEST_ASSERT_EQUAL(MODE_SLOTS, m.mode);
  TEST_ASSERT_EQUAL(0, m.printer);
}

void test_menu_pick_same_printer_just_closes() {
  Menu m;
  m.printer = 1;
  m.button(BTN_MENU, 3);
  TEST_ASSERT_EQUAL(ACT_CLOSE_LIST, m.button(BTN_SHORT, 3));
  TEST_ASSERT_EQUAL(1, m.printer);
  TEST_ASSERT_EQUAL(MODE_SLOTS, m.mode);
}

void test_menu_hold_again_cancels_list() {
  Menu m;
  m.button(BTN_MENU, 3);
  m.rotate(1, 3, 4);
  TEST_ASSERT_EQUAL(ACT_CLOSE_LIST, m.button(BTN_MENU, 3));
  TEST_ASSERT_EQUAL(MODE_SLOTS, m.mode);
  TEST_ASSERT_EQUAL(0, m.printer);
}

void test_menu_ota_from_anywhere() {
  Menu m;
  TEST_ASSERT_EQUAL(ACT_OTA, m.button(BTN_OTA, 2));
  m.button(BTN_MENU, 2);
  TEST_ASSERT_EQUAL(ACT_OTA, m.button(BTN_OTA, 2));
  TEST_ASSERT_EQUAL(MODE_SLOTS, m.mode);
}

void test_menu_list_needs_printers() {
  Menu m;
  TEST_ASSERT_EQUAL(ACT_NO_PRINTERS, m.button(BTN_MENU, 0));
  TEST_ASSERT_EQUAL(MODE_SLOTS, m.mode);
}

void test_menu_list_times_out() {
  Menu m;
  m.button(BTN_MENU, 2, 1000);
  TEST_ASSERT_EQUAL(ACT_NONE, m.tick(1000 + LIST_TIMEOUT_MS - 1));
  m.rotate(1, 2, 1, 5000);                     // activity re-arms the timeout
  TEST_ASSERT_EQUAL(ACT_NONE, m.tick(5000 + LIST_TIMEOUT_MS - 1));
  TEST_ASSERT_EQUAL(ACT_CLOSE_LIST, m.tick(5000 + LIST_TIMEOUT_MS));
  TEST_ASSERT_EQUAL(MODE_SLOTS, m.mode);
  TEST_ASSERT_EQUAL(ACT_NONE, m.tick(999999));
}

// ---- saved choice ----------------------------------------------------------------

static std::vector<SlotEntry> slots(std::initializer_list<const char*> labels) {
  std::vector<SlotEntry> v;
  for (auto l : labels) { SlotEntry e; e.label = l; v.push_back(e); }
  return v;
}

void test_find_printer() {
  std::vector<PrinterEntry> p = {{"a", "A"}, {"b", "B"}};
  TEST_ASSERT_EQUAL(1, findPrinter(p, "b"));
  TEST_ASSERT_EQUAL(0, findPrinter(p, "gone"));   // removed -> first printer
  TEST_ASSERT_EQUAL(0, findPrinter(p, ""));
  std::vector<PrinterEntry> none;
  TEST_ASSERT_EQUAL(-1, findPrinter(none, "a"));
}

void test_find_slot_by_label_survives_layout_change() {
  auto before = slots({"A1", "A2", "A3", "A4", "HT-A", "Ext-L"});
  int i = findSlot(before, "HT-A");
  TEST_ASSERT_EQUAL(4, i);
  // a second AMS was added in front of the HT: same label, new position
  auto after = slots({"A1", "A2", "A3", "A4", "B1", "B2", "B3", "B4", "HT-A", "Ext-L"});
  TEST_ASSERT_EQUAL(8, findSlot(after, "HT-A"));
  // the HT unit went away: fall back to the first slot
  auto gone = slots({"A1", "A2", "A3", "A4", "Ext-L"});
  TEST_ASSERT_EQUAL(0, findSlot(gone, "HT-A"));
  // case differences still match
  TEST_ASSERT_EQUAL(4, findSlot(gone, "ext-l"));
  TEST_ASSERT_EQUAL(-1, findSlot(slots({}), "A1"));
}

// ---- display helpers ----------------------------------------------------------------

void test_marquee_short_text_static() {
  TEST_ASSERT_EQUAL_STRING("A1", marquee("A1", 7, 0).c_str());
  TEST_ASSERT_EQUAL_STRING("A1", marquee("A1", 7, 99).c_str());
  TEST_ASSERT_EQUAL_STRING("1234567", marquee("1234567", 7, 5).c_str());
}

void test_marquee_long_text_scrolls() {
  std::string t = "Ext-Left-2";               // 10 chars in a 7-char window
  TEST_ASSERT_EQUAL_STRING("Ext-Lef", marquee(t, 7, 0).c_str());
  TEST_ASSERT_EQUAL_STRING("xt-Left", marquee(t, 7, 1).c_str());
  // the text is followed by a gap, then wraps around to the start
  std::string loop = t + MARQUEE_GAP;
  TEST_ASSERT_EQUAL_STRING(marquee(t, 7, 0).c_str(), marquee(t, 7, loop.size()).c_str());
  TEST_ASSERT_EQUAL(7, (int)marquee(t, 7, 12).size());
  TEST_ASSERT_EQUAL_STRING("", marquee(t, 0, 3).c_str());
}

void test_label_text_size() {
  TEST_ASSERT_EQUAL(3, labelTextSize(2));
  TEST_ASSERT_EQUAL(3, labelTextSize(7));
  TEST_ASSERT_EQUAL(2, labelTextSize(8));
  TEST_ASSERT_EQUAL(2, labelTextSize(30));
  TEST_ASSERT_EQUAL(7, labelColumns(3));
  TEST_ASSERT_EQUAL(10, labelColumns(2));
}

// ---- bounded memory --------------------------------------------------------------

void test_oversize_fields_truncated() {
  std::string longLabel(100, 'L');
  std::string longName(100, 'N');
  std::string j = "[{\"label\":\"" + longLabel + "\",\"say\":\"" + std::string(100, 'a') +
                  "\",\"type\":\"" + std::string(100, 'T') + "\",\"spool\":{\"name\":\"" + longName + "\"}}]";
  std::vector<SlotEntry> s;
  TEST_ASSERT_TRUE(parseSlots(j.c_str(), s));
  TEST_ASSERT_EQUAL(1, (int)s.size());
  TEST_ASSERT_EQUAL((int)MAX_FIELD, (int)s[0].label.size());
  TEST_ASSERT_EQUAL((int)MAX_FIELD, (int)s[0].type.size());
  TEST_ASSERT_EQUAL((int)MAX_FIELD, (int)s[0].spool.size());
  std::vector<PrinterEntry> p;
  std::string pj = "[{\"id\":\"p1\",\"name\":\"" + longName + "\",\"say\":[\"" + std::string(60, 'x') + "\"]}]";
  TEST_ASSERT_TRUE(parsePrinters(pj.c_str(), p));
  TEST_ASSERT_EQUAL((int)MAX_FIELD, (int)p[0].name.size());
}

void test_truncation_keeps_utf8_whole() {
  // 39 ASCII chars then a 2-byte char: cutting at 40 bytes would split it
  std::string label = std::string(39, 'A') + "\xc3\xa9" + "tail";
  std::vector<SlotEntry> s;
  TEST_ASSERT_TRUE(parseSlots(("[{\"label\":\"" + label + "\"}]").c_str(), s));
  TEST_ASSERT_EQUAL(39, (int)s[0].label.size());
}

void test_overlong_printer_id_skipped() {
  // an id is never truncated (it goes back in URLs); one too long to be real is dropped
  std::vector<PrinterEntry> p;
  std::string j = "[{\"id\":\"" + std::string(MAX_ID + 1, 'i') + "\"},{\"id\":\"ok\"}]";
  TEST_ASSERT_TRUE(parsePrinters(j.c_str(), p));
  TEST_ASSERT_EQUAL(1, (int)p.size());
  TEST_ASSERT_EQUAL_STRING("ok", p[0].id.c_str());
}

void test_oversize_list_rejected() {
  std::string j = "[";
  int n = 0;
  while (j.size() <= MAX_RESPONSE_BYTES) {
    if (n++) j += ",";
    j += "{\"label\":\"A1\",\"kind\":\"ams\",\"type\":\"PLA\",\"spool\":{\"name\":\"Spool\"}}";
  }
  j += "]";
  std::vector<SlotEntry> s = slots({"keep"});
  TEST_ASSERT_FALSE(parseSlots(j.c_str(), s));
  TEST_ASSERT_EQUAL(1, (int)s.size());          // last good list stays
  std::vector<PrinterEntry> p;
  TEST_ASSERT_FALSE(parsePrinters(j.c_str(), p));
  TEST_ASSERT_TRUE(responseTooBig((int)MAX_RESPONSE_BYTES + 1));
  TEST_ASSERT_FALSE(responseTooBig((int)MAX_RESPONSE_BYTES));
  TEST_ASSERT_FALSE(responseTooBig(-1));        // unknown length (chunked): read with a cap instead
}

void test_command_ack_accepted_only_on_200() {
  // a reboot is carried out only after the Hub cleared it; a lost (-1, 0) or refused ack must not restart the reader
  TEST_ASSERT_TRUE(commandAckAccepted(200));
  TEST_ASSERT_FALSE(commandAckAccepted(-1));
  TEST_ASSERT_FALSE(commandAckAccepted(0));
  TEST_ASSERT_FALSE(commandAckAccepted(401));
  TEST_ASSERT_FALSE(commandAckAccepted(500));
}

void test_unknown_fields_dropped() {
  // the filter keeps only known fields, so a big unknown field costs nothing after parsing
  std::string j = "[{\"label\":\"A1\",\"junk\":{\"deep\":[1,2,3,\"" + std::string(500, 'z') + "\"]}}]";
  std::vector<SlotEntry> s;
  TEST_ASSERT_TRUE(parseSlots(j.c_str(), s));
  TEST_ASSERT_EQUAL_STRING("A1", s[0].label.c_str());
}

// ---- slots belong to one printer ---------------------------------------------------

void test_slot_cache_keeps_list_on_same_printer_failure() {
  SlotCache c;
  c.apply("h2d", true, slots({"A1", "A2"}));
  TEST_ASSERT_TRUE(c.usableFor("h2d"));
  c.apply("h2d", false, {});                    // a refresh failed: keep the last good list
  TEST_ASSERT_TRUE(c.usableFor("h2d"));
  TEST_ASSERT_EQUAL(2, (int)c.slots.size());
}

void test_slot_cache_clears_on_other_printer_failure() {
  SlotCache c;
  c.apply("h2d", true, slots({"A1", "A2"}));
  c.apply("x1c", false, {});                    // switched printer, fetch failed
  TEST_ASSERT_FALSE(c.usableFor("x1c"));
  TEST_ASSERT_FALSE(c.usableFor("h2d"));
  TEST_ASSERT_EQUAL(0, (int)c.slots.size());
  c.apply("x1c", true, slots({"Ext"}));
  TEST_ASSERT_TRUE(c.usableFor("x1c"));
  TEST_ASSERT_FALSE(c.usableFor("h2d"));        // never H2D's slots for another printer
}

void test_slot_cache_empty_list_not_usable() {
  SlotCache c;
  c.apply("p", true, {});
  TEST_ASSERT_FALSE(c.usableFor("p"));
}

// ---- saved label wins until the knob is turned -------------------------------------

void test_wanted_label_prefers_saved() {
  TEST_ASSERT_EQUAL_STRING("HT-B", wantedLabel("HT-B", "A1", false).c_str());
  TEST_ASSERT_EQUAL_STRING("A3", wantedLabel("HT-B", "A3", true).c_str());   // turned, not yet saved
  TEST_ASSERT_EQUAL_STRING("A1", wantedLabel("", "A1", false).c_str());      // nothing saved yet
}

void test_unit_dropping_out_briefly_keeps_selection() {
  std::string saved = "HT-B";
  auto full = slots({"A1", "A2", "A3", "A4", "HT-A", "HT-B"});
  auto dropped = slots({"A1", "A2", "A3", "A4", "HT-A"});
  int i = findSlot(full, wantedLabel(saved, "", false));
  TEST_ASSERT_EQUAL(5, i);
  i = findSlot(dropped, wantedLabel(saved, full[i].label, false));
  TEST_ASSERT_EQUAL(0, i);                      // shown on the first slot while HT-B is away...
  i = findSlot(full, wantedLabel(saved, dropped[i].label, false));
  TEST_ASSERT_EQUAL(5, i);                      // ...and back on HT-B when it returns
}

// ---- list refresh timing ---------------------------------------------------------

void test_lists_due_retries_fast_while_server_down() {
  TEST_ASSERT_FALSE(listsDue(10000, 0, false, true, 60000, 10000));    // not yet
  TEST_ASSERT_TRUE(listsDue(10001, 0, false, true, 60000, 10000));     // ~10 s, not 60 s
  TEST_ASSERT_TRUE(listsDue(10001, 0, false, false, 60000, 10000));    // screen off too
}

void test_lists_due_normal_refresh_needs_screen() {
  TEST_ASSERT_FALSE(listsDue(30000, 0, true, true, 60000, 10000));
  TEST_ASSERT_TRUE(listsDue(60001, 0, true, true, 60000, 10000));
  TEST_ASSERT_FALSE(listsDue(60001, 0, true, false, 60000, 10000));
}

void test_lists_due_survives_millis_wrap() {
  TEST_ASSERT_TRUE(listsDue(5000, 0xFFFFFFFFu - 9000, false, true, 60000, 10000));   // 14 s apart
  TEST_ASSERT_FALSE(listsDue(5000, 0xFFFFFFFFu - 4000, false, true, 60000, 10000));  // 9 s apart
}

// Dead server, the real timing: how much of the time is the loop blocked in refreshes?
static double deadServerBlockedShare(uint32_t totalMs, uint32_t& worstBlockMs) {
  uint32_t now = 0, lastAt = 0, blocked = 0; int fails = 1;   // boot refresh failed
  worstBlockMs = 0;
  while (now < totalMs) {
    if (listsDue(now, lastAt, false, true, 60000, listRetryMs(fails))) {
      now += LIST_QUICK_BLOCK_MS;                // the whole attempt times out
      blocked += LIST_QUICK_BLOCK_MS;
      if (LIST_QUICK_BLOCK_MS > worstBlockMs) worstBlockMs = LIST_QUICK_BLOCK_MS;
      lastAt = now; fails++;                     // stamped when the refresh ends
    } else {
      now += 50;                                 // a loop pass
    }
  }
  return (double)blocked / totalMs;
}

void test_dead_server_leaves_loop_responsive() {
  uint32_t worst;
  TEST_ASSERT_TRUE(deadServerBlockedShare(10 * 60000u, worst) < 0.20);
  TEST_ASSERT_TRUE(deadServerBlockedShare(60 * 60000u, worst) < 0.10);
  TEST_ASSERT_TRUE(worst <= 5000);               // one refresh never holds the loop > 5 s
}

void test_retry_backs_off_and_caps() {
  TEST_ASSERT_EQUAL(10000, listRetryMs(0));
  TEST_ASSERT_EQUAL(10000, listRetryMs(1));
  TEST_ASSERT_EQUAL(20000, listRetryMs(2));
  TEST_ASSERT_EQUAL(40000, listRetryMs(3));
  TEST_ASSERT_EQUAL(60000, listRetryMs(4));
  TEST_ASSERT_EQUAL(60000, listRetryMs(50));
}

// ---- tag gate ----------------------------------------------------------------------

void test_tag_gate_cooldown_for_same_tag() {
  TagGate g;
  TEST_ASSERT_TRUE(g.accept("a", 0, 2500));
  TEST_ASSERT_FALSE(g.accept("a", 2500, 2500));
  TEST_ASSERT_TRUE(g.accept("a", 2501, 2500));
  TEST_ASSERT_TRUE(g.accept("b", 2502, 2500));      // another tag counts at once
}

void test_tag_gate_held_tag_does_not_post_after_refused_tap() {
  TagGate g;
  TEST_ASSERT_TRUE(g.accept("a", 0, 2500));
  g.requireLift();                                   // "tap again" is showing
  TEST_ASSERT_FALSE(g.accept("a", 3000, 2500));      // held past the cooldown
  TEST_ASSERT_FALSE(g.accept("a", 60000, 2500));     // however long it stays
  TEST_ASSERT_FALSE(g.accept("b", 60001, 2500));     // a different tag needs a lift too
  for (int i = 0; i < LIFT_EMPTY_POLLS; i++) g.noTag();   // lifted
  TEST_ASSERT_TRUE(g.accept("a", 60100, 2500));      // presented again: counts
}

void test_tag_gate_missed_polls_do_not_count_as_lift() {
  TagGate g;
  TEST_ASSERT_TRUE(g.accept("a", 0, 2500));
  g.requireLift();
  // a tag at the edge of the field: a missed poll now and then, but it keeps coming back
  for (int round = 0; round < 5; round++) {
    for (int i = 0; i < LIFT_EMPTY_POLLS - 1; i++) g.noTag();
    TEST_ASSERT_FALSE(g.accept("a", 3000 + round, 2500));   // read again: run starts over
  }
  for (int i = 0; i < LIFT_EMPTY_POLLS; i++) g.noTag();     // really gone
  TEST_ASSERT_TRUE(g.accept("a", 9000, 2500));
}

// ---- OTA signature digest (ota_digest.h) -------------------------------------------

// The same vector and expected hex as test_sig2_preimage_matches_the_firmware in
// tools/test_ota_publish.py: image hash 00 01 .. 1f, build 1793600000.
static const char* OTA_PREIMAGE_HEX =
    "666b2d7265616465722d6f746101000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f000000006ae82a00";

void test_ota_sig_preimage_matches_publisher() {
  uint8_t hash[32];
  for (int i = 0; i < 32; i++) hash[i] = (uint8_t)i;
  std::string pre = otaSigPreimage(hash, 1793600000L);
  static const char* HEX = "0123456789abcdef";
  std::string hex;
  for (unsigned char c : pre) { hex.push_back(HEX[c >> 4]); hex.push_back(HEX[c & 15]); }
  TEST_ASSERT_EQUAL_STRING(OTA_PREIMAGE_HEX, hex.c_str());
}

// ---- settings over USB (settings.h) -----------------------------------------------

static const char* GOOD = R"({"ssid":"Home","pass":"password1","base":"https://kit.example.net/filament/reader/","token":"abcdefghijklmnop_-12"})";

void test_settings_parse_the_required_ones() {
  Settings s; std::string why;
  TEST_ASSERT_TRUE(parseSettings(GOOD, s, why));
  TEST_ASSERT_EQUAL_STRING("Home", s.ssid.c_str());
  TEST_ASSERT_EQUAL_STRING("https://kit.example.net/filament/reader", s.base.c_str());   // trailing slash dropped
  TEST_ASSERT_FALSE(s.buzzerLow);
  TEST_ASSERT_TRUE(s.otaKey.empty() && s.rootCa.empty());
}

void test_settings_optional_ones() {
  Settings s; std::string why;
  TEST_ASSERT_TRUE(parseSettings(R"({"ssid":"H","pass":"","base":"https://k/reader","token":"abcdefghijklmnop",)"
                                 R"("buzzer_low":true,"ota_key":"-----BEGIN PUBLIC KEY-----\nAAA\n-----END PUBLIC KEY-----\n"})",
                                 s, why));
  TEST_ASSERT_TRUE(s.buzzerLow);
  TEST_ASSERT_TRUE(s.otaKey.find("BEGIN PUBLIC KEY") != std::string::npos);
}

void test_settings_refused_leave_the_old_ones() {
  Settings s; s.ssid = "keep"; std::string why;
  const char* bad[] = {
    "not json", "[1]",
    R"({"pass":"p","base":"https://k/r","token":"abcdefghijklmnop"})",                          // no ssid
    R"({"ssid":"0123456789012345678901234567890123","base":"https://k/r","token":"abcdefghijklmnop"})",
    R"({"ssid":"H","base":"http://k/r","token":"abcdefghijklmnop"})",                            // not https
    R"({"ssid":"H","base":"https://k/r","token":"short"})",
    R"({"ssid":"H","base":"https://k/r","token":"abcdefghijklmnop q"})",
    R"({"ssid":"H","base":"https://k/r","token":"abcdefghijklmnop","ota_key":"nope"})",
    R"({"ssid":"H","base":"https://k/r","token":"abcdefghijklmnop","root_ca":"nope"})",
  };
  for (const char* j : bad) {
    why.clear();
    TEST_ASSERT_FALSE_MESSAGE(parseSettings(j, s, why), j);
    TEST_ASSERT_FALSE(why.empty());
    TEST_ASSERT_EQUAL_STRING("keep", s.ssid.c_str());
  }
}

void test_settings_wifi_password_length() {
  Settings s; s.ssid = "keep"; std::string why;
  std::string base = R"(,"base":"https://k/r","token":"abcdefghijklmnop"})";
  for (const char* pw : {"p", "1234567"}) {
    why.clear();
    std::string j = std::string(R"({"ssid":"H","pass":")") + pw + "\"" + base;
    TEST_ASSERT_FALSE_MESSAGE(parseSettings(j.c_str(), s, why), pw);
    TEST_ASSERT_TRUE_MESSAGE(why.find("8 to 63 characters, or empty") != std::string::npos, why.c_str());
    TEST_ASSERT_EQUAL_STRING("keep", s.ssid.c_str());
  }
  std::string tooLong = std::string(R"({"ssid":"H","pass":")") + std::string(64, 'x') + "\"" + base;
  why.clear();
  TEST_ASSERT_FALSE(parseSettings(tooLong.c_str(), s, why));
  TEST_ASSERT_TRUE(why.find("8 to 63 characters, or empty") != std::string::npos);
  for (const std::string& pw : {std::string("12345678"), std::string(63, 'x')}) {
    std::string j = std::string(R"({"ssid":"H","pass":")") + pw + "\"" + base;
    TEST_ASSERT_TRUE_MESSAGE(parseSettings(j.c_str(), s, why), pw.c_str());
    TEST_ASSERT_EQUAL_STRING(pw.c_str(), s.pass.c_str());
  }
}

// ---- hub_ip, printer, the Hub's address, the start report ----------------------------

void test_settings_hub_ip_and_printer() {
  Settings s; std::string why;
  TEST_ASSERT_TRUE(parseSettings(R"({"ssid":"H","pass":"","base":"https://hub.local:8443/reader","token":"abcdefghijklmnop",)"
                                 R"("hub_ip":"192.168.1.20","printer":"h2d-1"})", s, why));
  TEST_ASSERT_EQUAL_STRING("192.168.1.20", s.hubIp.c_str());
  TEST_ASSERT_EQUAL_STRING("h2d-1", s.printer.c_str());
  // an old line (no hub_ip, no printer) still parses, both empty
  Settings old; std::string w2;
  TEST_ASSERT_TRUE(parseSettings(GOOD, old, w2));
  TEST_ASSERT_TRUE(old.hubIp.empty() && old.printer.empty());
  // "Choose on the reader" is an empty printer
  Settings none;
  TEST_ASSERT_TRUE(parseSettings(R"({"ssid":"H","base":"https://k/r","token":"abcdefghijklmnop","hub_ip":"","printer":""})", none, w2));
  TEST_ASSERT_TRUE(none.hubIp.empty() && none.printer.empty());
}

void test_settings_bad_hub_ip_and_printer_refused() {
  Settings s; s.ssid = "keep"; std::string why;
  const char* bad[] = {
    R"({"ssid":"H","base":"https://k/r","token":"abcdefghijklmnop","hub_ip":"hub.local"})",
    R"({"ssid":"H","base":"https://k/r","token":"abcdefghijklmnop","hub_ip":"192.168.1"})",
    R"({"ssid":"H","base":"https://k/r","token":"abcdefghijklmnop","hub_ip":"192.168.1.256"})",
    R"({"ssid":"H","base":"https://k/r","token":"abcdefghijklmnop","hub_ip":"1.2.3.4.5"})",
    R"({"ssid":"H","base":"https://k/r","token":"abcdefghijklmnop","printer":"0123456789012345678901234567890123456789012345678901234567890123456789"})",
  };
  for (const char* j : bad) {
    why.clear();
    TEST_ASSERT_FALSE_MESSAGE(parseSettings(j, s, why), j);
    TEST_ASSERT_FALSE(why.empty());
    TEST_ASSERT_EQUAL_STRING("keep", s.ssid.c_str());
  }
}

void test_parse_base() {
  BaseParts a = parseBase("https://hub.local:8443/reader");
  TEST_ASSERT_TRUE(a.ok);
  TEST_ASSERT_EQUAL_STRING("hub.local", a.host.c_str());
  TEST_ASSERT_EQUAL_UINT16(8443, a.port);
  BaseParts b = parseBase("https://filament.example.net/filament/reader");
  TEST_ASSERT_TRUE(b.ok);
  TEST_ASSERT_EQUAL_STRING("filament.example.net", b.host.c_str());
  TEST_ASSERT_EQUAL_UINT16(443, b.port);
  TEST_ASSERT_FALSE(parseBase("http://hub.local/reader").ok);
  TEST_ASSERT_FALSE(parseBase("https:///reader").ok);
  TEST_ASSERT_FALSE(parseBase("https://hub.local:99999/reader").ok);
  TEST_ASSERT_FALSE(parseBase("https://hub.local:/reader").ok);
  TEST_ASSERT_FALSE(parseBase("https://hub.local:80a/reader").ok);
  TEST_ASSERT_FALSE(parseBase("https://user@hub.local/reader").ok);
}

void test_local_name_and_ipv4() {
  TEST_ASSERT_TRUE(isLocalName("hub.local"));
  TEST_ASSERT_TRUE(isLocalName("Hub.LOCAL"));
  TEST_ASSERT_TRUE(isLocalName("hub.local."));
  TEST_ASSERT_FALSE(isLocalName("local"));
  TEST_ASSERT_FALSE(isLocalName(".local"));
  TEST_ASSERT_FALSE(isLocalName("hub.localhost"));
  TEST_ASSERT_FALSE(isLocalName("filament.example.net"));
  TEST_ASSERT_TRUE(isIpv4("192.168.1.20"));
  TEST_ASSERT_FALSE(isIpv4(""));
  TEST_ASSERT_FALSE(isIpv4("192.168.1."));
  TEST_ASSERT_FALSE(isIpv4("192.168.1.2x"));
  TEST_ASSERT_FALSE(isIpv4("1234.1.1.1"));
}

void test_hub_address_mdns_first() {
  uint32_t askedMs = 0; std::string askedHost;
  MdnsLookup found = [&](const std::string& h, uint32_t ms, std::string& ip) { askedHost = h; askedMs = ms; ip = "10.0.0.7"; return true; };
  HubAddress a = chooseHubAddress("https://hub.local:8443/reader", "192.168.1.20", found);
  TEST_ASSERT_EQUAL(ADDR_MDNS, a.source);
  TEST_ASSERT_EQUAL_STRING("10.0.0.7", a.ip.c_str());
  TEST_ASSERT_EQUAL_STRING("hub.local", a.host.c_str());     // the certificate is checked against the name, not the address
  TEST_ASSERT_EQUAL_UINT16(8443, a.port);
  TEST_ASSERT_EQUAL_STRING("hub.local", askedHost.c_str());
  TEST_ASSERT_EQUAL_UINT32(2000, askedMs);                    // bounded
}

void test_hub_address_falls_back_to_hub_ip() {
  MdnsLookup none = [](const std::string&, uint32_t, std::string&) { return false; };
  HubAddress a = chooseHubAddress("https://hub.local:8443/reader", "192.168.1.20", none);
  TEST_ASSERT_EQUAL(ADDR_HUB_IP, a.source);
  TEST_ASSERT_EQUAL_STRING("192.168.1.20", a.ip.c_str());
  TEST_ASSERT_EQUAL_STRING("hub.local", a.host.c_str());
  // a lookup that answers with junk counts as no answer
  MdnsLookup junk = [](const std::string&, uint32_t, std::string& ip) { ip = "not-an-ip"; return true; };
  TEST_ASSERT_EQUAL(ADDR_HUB_IP, chooseHubAddress("https://hub.local/reader", "192.168.1.20", junk).source);
  // nothing answers and no hub_ip: nothing to connect to
  TEST_ASSERT_EQUAL(ADDR_NONE, chooseHubAddress("https://hub.local/reader", "", none).source);
}

void test_hub_address_old_behaviour_for_other_hosts() {
  bool asked = false;
  MdnsLookup spy = [&](const std::string&, uint32_t, std::string&) { asked = true; return false; };
  // a reader flashed earlier: the public address, no hub_ip
  HubAddress a = chooseHubAddress("https://filament.example.net/filament/reader", "", spy);
  TEST_ASSERT_EQUAL(ADDR_BY_NAME, a.source);
  TEST_ASSERT_EQUAL_STRING("filament.example.net", a.host.c_str());
  TEST_ASSERT_EQUAL_UINT16(443, a.port);
  TEST_ASSERT_FALSE(asked);
  TEST_ASSERT_EQUAL(ADDR_NONE, chooseHubAddress("not a base", "192.168.1.20", spy).source);
}

void test_hub_addresses_fall_back_to_hub_ip_after_mdns() {
  MdnsLookup found = [](const std::string&, uint32_t, std::string& ip) { ip = "10.0.0.7"; return true; };
  auto l = hubAddresses("https://hub.local:8443/reader", "192.168.1.20", "", 1000, found);
  TEST_ASSERT_EQUAL_UINT(2, l.size());                       // the mDNS address first, hub_ip when it does not connect
  TEST_ASSERT_EQUAL(ADDR_MDNS, l[0].source);
  TEST_ASSERT_EQUAL_STRING("10.0.0.7", l[0].ip.c_str());
  TEST_ASSERT_EQUAL(ADDR_HUB_IP, l[1].source);
  TEST_ASSERT_EQUAL_STRING("192.168.1.20", l[1].ip.c_str());
  TEST_ASSERT_EQUAL_STRING("hub.local", l[1].host.c_str());  // the name checked is the same for both
  // the same address twice is tried once
  MdnsLookup same = [](const std::string&, uint32_t, std::string& ip) { ip = "192.168.1.20"; return true; };
  TEST_ASSERT_EQUAL_UINT(1, hubAddresses("https://hub.local/reader", "192.168.1.20", "", 1000, same).size());
  // mDNS silent: hub_ip alone; no hub_ip: nothing
  MdnsLookup none = [](const std::string&, uint32_t, std::string&) { return false; };
  TEST_ASSERT_EQUAL_UINT(1, hubAddresses("https://hub.local/reader", "192.168.1.20", "", 1000, none).size());
  TEST_ASSERT_EQUAL_UINT(0, hubAddresses("https://hub.local/reader", "", "", 1000, none).size());
}

void test_hub_addresses_cached_skips_the_lookup() {
  int asked = 0;
  MdnsLookup spy = [&](const std::string&, uint32_t, std::string& ip) { asked++; ip = "10.0.0.9"; return true; };
  auto l = hubAddresses("https://hub.local/reader", "192.168.1.20", "10.0.0.7", 1000, spy);
  TEST_ASSERT_EQUAL_INT(0, asked);
  TEST_ASSERT_EQUAL_UINT(2, l.size());
  TEST_ASSERT_EQUAL(ADDR_CACHED, l[0].source);
  TEST_ASSERT_EQUAL(ADDR_HUB_IP, l[1].source);               // the cached address failing still leaves hub_ip
  // a reader flashed earlier: one entry by name, no lookup, no hub_ip
  auto o = hubAddresses("https://filament.example.net/filament/reader", "", "", 1000, spy);
  TEST_ASSERT_EQUAL_UINT(1, o.size());
  TEST_ASSERT_EQUAL(ADDR_BY_NAME, o[0].source);
  TEST_ASSERT_EQUAL_INT(0, asked);
  TEST_ASSERT_EQUAL_UINT(0, hubAddresses("not a base", "192.168.1.20", "", 1000, spy).size());
}

void test_hub_connect_budget_is_shared() {
  TEST_ASSERT_EQUAL_UINT32(10000, HUB_CONNECT_BUDGET_MS);
  TEST_ASSERT_EQUAL_UINT(10, HANDSHAKE_S);
  TEST_ASSERT_EQUAL_UINT32(2000, mdnsSliceMs(5000));         // about 2 s for mDNS
  TEST_ASSERT_EQUAL_UINT32(1000, mdnsSliceMs(2000));         // a short budget leaves half for the connect
  // an address that does not answer: the slices of all the addresses together stay inside the budget
  uint32_t elapsed = mdnsSliceMs(5000);                      // mDNS found nothing and used its whole slice
  uint32_t first = connectSliceMs(5000, elapsed, 1);         // only hub_ip left
  TEST_ASSERT_EQUAL_UINT32(3000, first);
  TEST_ASSERT_TRUE(elapsed + first <= 5000);
  // two addresses (cached or mDNS, then hub_ip) split what is left, the first cannot eat the second's time
  uint32_t a = connectSliceMs(5000, 0, 2);
  TEST_ASSERT_EQUAL_UINT32(2500, a);
  uint32_t b = connectSliceMs(5000, a, 1);
  TEST_ASSERT_TRUE(a + b <= 5000);
  TEST_ASSERT_EQUAL_UINT32(0, connectSliceMs(5000, 5000, 1)); // used up: no further try
  TEST_ASSERT_EQUAL_UINT32(0, connectSliceMs(5000, 4950, 1)); // too little to be a connect
  TEST_ASSERT_EQUAL_UINT32(100, connectSliceMs(5000, 4900, 1)); // exactly MIN_CONNECT_SLICE_MS: still tried
  TEST_ASSERT_EQUAL_UINT32(0, connectSliceMs(5000, 4901, 1));   // one ms below MIN_CONNECT_SLICE_MS: skipped
  TEST_ASSERT_EQUAL_UINT32(0, connectSliceMs(5000, 0, 0));
}

void test_mdns_starts_whenever_wifi_is_up() {
  TEST_ASSERT_TRUE(mdnsNeedsStart(true, false, false));      // Wi-Fi came up after boot (a late router): start
  TEST_ASSERT_FALSE(mdnsNeedsStart(false, false, false));    // no Wi-Fi: nothing to start on
  TEST_ASSERT_FALSE(mdnsNeedsStart(true, true, false));      // running
  TEST_ASSERT_TRUE(mdnsNeedsStart(true, true, true));        // reconnected with a new address: restart
  TEST_ASSERT_FALSE(mdnsNeedsStart(false, true, true));      // address event but Wi-Fi gone again: wait
}

void test_start_printer() {
  TEST_ASSERT_EQUAL_STRING("h2d", startPrinter("x1c", "h2d", true).c_str());   // just set up with a printer
  TEST_ASSERT_EQUAL_STRING("x1c", startPrinter("x1c", "h2d", false).c_str());  // later: the knob's choice stays
  TEST_ASSERT_EQUAL_STRING("x1c", startPrinter("x1c", "", true).c_str());      // "Choose on the reader"
  TEST_ASSERT_EQUAL_STRING("", startPrinter("", "", true).c_str());
}

void test_boot_report_wifi_before_the_hub() {
  BootReport r;
  TEST_ASSERT_EQUAL_STRING("FK-READER 7 configured=1 wifi=- server=-", helloLine(7, true, r.wifiText(), r.serverText()).c_str());
  r.wifi(true);       // associated: reported now, no Hub call made yet
  TEST_ASSERT_EQUAL_STRING("FK-READER 7 configured=1 wifi=ok server=-", helloLine(7, true, r.wifiText(), r.serverText()).c_str());
  r.server(200);
  TEST_ASSERT_EQUAL_STRING("ok", r.serverText());
  TEST_ASSERT_EQUAL_STRING("ok", r.wifiText());
}

void test_boot_report_server_states() {
  BootReport r;
  r.wifi(true);
  r.server(401); TEST_ASSERT_EQUAL_STRING("unauth", r.serverText());
  r.server(403); TEST_ASSERT_EQUAL_STRING("unauth", r.serverText());
  r.server(-1);  TEST_ASSERT_EQUAL_STRING("fail", r.serverText());      // no reply (also the 5 s bound running out)
  r.server(0);   TEST_ASSERT_EQUAL_STRING("fail", r.serverText());
  r.server(200); TEST_ASSERT_EQUAL_STRING("ok", r.serverText());
  // any other HTTP status is an answer: the Hub was reached (409 = the printers feature is off, 502 = its own hop)
  r.server(409); TEST_ASSERT_EQUAL_STRING("ok", r.serverText());
  r.server(500); TEST_ASSERT_EQUAL_STRING("ok", r.serverText());
  r.server(502); TEST_ASSERT_EQUAL_STRING("ok", r.serverText());
  r.server(HTTP_TOO_BIG); TEST_ASSERT_EQUAL_STRING("ok", r.serverText());   // the reply came, only too big
  r.server(-1);  TEST_ASSERT_EQUAL_STRING("fail", r.serverText());
  BootReport down;
  down.wifi(false);
  TEST_ASSERT_EQUAL_STRING("fail", down.wifiText());
  TEST_ASSERT_EQUAL_STRING("-", down.serverText());                      // Wi-Fi down: the Hub was not asked
  TEST_ASSERT_EQUAL_UINT(5000, HUB_CHECK_MS);
  TEST_ASSERT_EQUAL_UINT(45000, SETUP_REACH_WINDOW_MS);
}

void test_compiled_settings_copied_again_when_they_change() {
  Settings built; built.ssid = "Home"; built.pass = "pw"; built.base = "https://k/reader"; built.token = "abcdefghijklmnop";
  std::string stamp = settingsStamp(built);
  TEST_ASSERT_EQUAL(16, (int)stamp.size());
  Settings empty;
  TEST_ASSERT_TRUE(adoptCompiled(empty, "", stamp));               // first start: flash holds nothing
  TEST_ASSERT_TRUE(adoptCompiled(empty, stamp, stamp));            // flash wiped but the stamp left: copy again
  Settings usb = built; usb.token = "written_over_usb_1";        // FK-SET later; flash already holds settings
  TEST_ASSERT_FALSE(adoptCompiled(usb, stamp, stamp));             // same build again: USB settings win
  Settings rebuilt = built; rebuilt.token = "new_token_after_revoke";
  TEST_ASSERT_FALSE(adoptCompiled(usb, stamp, settingsStamp(rebuilt)));  // even with new secrets.h: flash wins
  TEST_ASSERT_FALSE(adoptCompiled(usb, "", stamp));                // flash from before stamps: flash still wins
  // every field counts, and fields don't run into each other
  Settings a = built; a.pass = "pw2"; TEST_ASSERT_TRUE(settingsStamp(a) != stamp);
  a = built; a.otaKey = "k"; TEST_ASSERT_TRUE(settingsStamp(a) != stamp);
  a = built; a.rootCa = "c"; TEST_ASSERT_TRUE(settingsStamp(a) != stamp);
  a = built; a.buzzerLow = true; TEST_ASSERT_TRUE(settingsStamp(a) != stamp);
  a = built; a.ssid = "Hom"; a.pass = "epw"; TEST_ASSERT_TRUE(settingsStamp(a) != stamp);
  a = built; a.hubIp = "192.168.1.20"; TEST_ASSERT_TRUE(settingsStamp(a) != stamp);
  a = built; a.hubIp.clear(); TEST_ASSERT_EQUAL_STRING(stamp.c_str(), settingsStamp(a).c_str());   // unset: the old stamp
}

void test_compiled_hub_ip_is_copied_into_flash_but_a_stored_one_wins() {
  // loadSettings (main.cpp) sets compiled.hubIp = READER_HUB_IP and copies `compiled` whole when adoptCompiled says so.
  Settings built; built.ssid = "Home"; built.pass = "pw"; built.base = "https://hub.local/reader"; built.token = "abcdefghijklmnop";
  built.hubIp = "192.168.1.20";
  std::string stamp = settingsStamp(built);
  Settings flash;
  TEST_ASSERT_TRUE(adoptCompiled(flash, "", stamp));                // first start: hub_ip goes into flash with the rest
  flash = built;                                                    // a later image without secrets.h reads it from there
  MdnsLookup none = [](const std::string&, uint32_t, std::string&) { return false; };
  auto l = hubAddresses(flash.base, flash.hubIp, "", 1000, none);
  TEST_ASSERT_EQUAL_UINT(1, l.size());
  TEST_ASSERT_EQUAL(ADDR_HUB_IP, l[0].source);
  TEST_ASSERT_EQUAL_STRING("192.168.1.20", l[0].ip.c_str());
  Settings usb = built; usb.hubIp = "192.168.1.99";                 // FK-SET afterwards: same build, so the stored value wins
  TEST_ASSERT_FALSE(adoptCompiled(usb, stamp, stamp));
  l = hubAddresses(usb.base, usb.hubIp, "", 1000, none);
  TEST_ASSERT_EQUAL_STRING("192.168.1.99", l[0].ip.c_str());
}

void test_commands() {
  std::string arg;
  TEST_ASSERT_EQUAL(CMD_HELLO, command("FK?", arg));
  TEST_ASSERT_EQUAL(CMD_SET, command("FK-SET {\"a\":1}", arg));
  TEST_ASSERT_EQUAL_STRING("{\"a\":1}", arg.c_str());
  TEST_ASSERT_EQUAL(CMD_OTHER, command("hello", arg));
  TEST_ASSERT_EQUAL(CMD_NONE, command("", arg));
}

void test_line_reader_drops_cr_and_overlong_lines() {
  LineReader r; std::string line;
  for (char c : std::string("FK?\r")) TEST_ASSERT_FALSE(r.push(c, line));
  TEST_ASSERT_TRUE(r.push('\n', line));
  TEST_ASSERT_EQUAL_STRING("FK?", line.c_str());
  for (size_t i = 0; i < MAX_LINE + 10; i++) r.push('x', line);
  TEST_ASSERT_FALSE(r.push('\n', line));                     // too long: thrown away whole
  for (char c : std::string("FK?")) r.push(c, line);
  TEST_ASSERT_TRUE(r.push('\n', line));
  TEST_ASSERT_EQUAL_STRING("FK?", line.c_str());
}

void test_hello_line() {
  TEST_ASSERT_EQUAL_STRING("FK-READER 1731400000 configured=1 wifi=ok server=unauth",
                           helloLine(1731400000L, true, "ok", "unauth").c_str());
}

void test_slot_remaining_grams_and_spool_info() {
  std::vector<SlotEntry> s;
  TEST_ASSERT_TRUE(parseSlots(R"([
    {"label":"A1","present":true,"type":"PLA","spool":{"id":12,"name":"Polymaker Grey","remaining_g":420}},
    {"label":"A2","present":false,"type":"","spool":null},
    {"label":"A3","present":true,"type":"PETG","spool":{"id":13,"name":"Prusament"}}
  ])", s));
  TEST_ASSERT_EQUAL(3, (int)s.size());
  TEST_ASSERT_EQUAL(420, s[0].remainingGrams);
  TEST_ASSERT_EQUAL(-1, s[1].remainingGrams);
  TEST_ASSERT_EQUAL(-1, s[2].remainingGrams);
  TEST_ASSERT_EQUAL_STRING("PLA Polymaker Grey\n420 g left", spoolInfoText(s[0]).c_str());
  TEST_ASSERT_EQUAL_STRING("empty", spoolInfoText(s[1]).c_str());
  TEST_ASSERT_EQUAL_STRING("PETG Prusament", spoolInfoText(s[2]).c_str());
}

void test_unload_body_and_scan_unloaded() {
  TEST_ASSERT_EQUAL_STRING(R"({"printer":"SER1","slot":"A1"})", unloadBody("SER1", "A1").c_str());
  ScanResult r = parseScanResult(200, R"({"status":"unloaded","message":"A1 -> Shelf A","filament":"PLA"})");
  TEST_ASSERT_EQUAL(SCAN_UNLOADED, r.status);
  TEST_ASSERT_EQUAL_STRING("A1 -> Shelf A", r.message.c_str());
  TEST_ASSERT_EQUAL_STRING("PLA", r.filament.c_str());
  TEST_ASSERT_EQUAL(FB_OK, feedbackFor(SCAN_UNLOADED));
  TEST_ASSERT_EQUAL_STRING("Unloaded", headline(SCAN_UNLOADED));
  TEST_ASSERT_EQUAL(SCAN_ERROR, parseScanResult(500, R"({"status":"unloaded"})").status);
}

// RTA-X0306: the Hub marks a slot it refuses to unload (the printer's "auto" row) "can_unload": false.
void test_unload_offered_only_where_the_hub_allows_it() {
  std::vector<SlotEntry> s;
  TEST_ASSERT_TRUE(parseSlots(R"([
    {"label":"auto","present":null,"type":"","spool":null,"can_unload":false},
    {"label":"A1","can_unload":true},
    {"label":"A2"},
    {"label":"A3","can_unload":"no"}
  ])", s));
  TEST_ASSERT_EQUAL(4, (int)s.size());
  TEST_ASSERT_FALSE(s[0].canUnload);
  TEST_ASSERT_TRUE(s[1].canUnload);
  TEST_ASSERT_TRUE(s[2].canUnload);    // missing: offered, as before the field
  TEST_ASSERT_TRUE(s[3].canUnload);    // only a JSON false hides it
  TEST_ASSERT_FALSE(unloadOffered(&s[0]));
  TEST_ASSERT_TRUE(unloadOffered(&s[1]));
  TEST_ASSERT_TRUE(unloadOffered(&s[2]));
  TEST_ASSERT_TRUE(unloadOffered(nullptr));   // no slot yet: the item stays and says "No slot"
}

void test_menu_quick_actions() {
  Menu m;
  TEST_ASSERT_EQUAL(ACT_OPEN_ACTIONS, m.openActions(100));
  TEST_ASSERT_EQUAL(MODE_ACTIONS, m.mode);
  TEST_ASSERT_EQUAL(0, m.actionCursor);

  TEST_ASSERT_EQUAL(ACT_CURSOR_MOVED, m.rotate(1, 2, 4, 200));
  TEST_ASSERT_EQUAL(1, m.actionCursor);
  TEST_ASSERT_EQUAL(ACT_ACTION_UNLOAD, m.button(BTN_SHORT, 2, 300));
  TEST_ASSERT_EQUAL(MODE_SLOTS, m.mode);

  TEST_ASSERT_EQUAL(ACT_OPEN_ACTIONS, m.openActions(400));
  TEST_ASSERT_EQUAL(ACT_ACTION_SP_INFO, m.button(BTN_SHORT, 2, 500));
  TEST_ASSERT_EQUAL(MODE_SLOTS, m.mode);

  TEST_ASSERT_EQUAL(ACT_OPEN_ACTIONS, m.openActions(600));
  TEST_ASSERT_EQUAL(ACT_CURSOR_MOVED, m.rotate(-1, 2, 4, 700));
  TEST_ASSERT_EQUAL(2, m.actionCursor);
  TEST_ASSERT_EQUAL(ACT_CLOSE_LIST, m.button(BTN_SHORT, 2, 800));
  TEST_ASSERT_EQUAL(MODE_SLOTS, m.mode);

  TEST_ASSERT_EQUAL(ACT_OPEN_ACTIONS, m.openActions(1000));
  TEST_ASSERT_EQUAL(ACT_NONE, m.tick(1000 + LIST_TIMEOUT_MS - 1));
  TEST_ASSERT_EQUAL(ACT_CLOSE_LIST, m.tick(1000 + LIST_TIMEOUT_MS));
  TEST_ASSERT_EQUAL(MODE_SLOTS, m.mode);
}

// ---- remote config ----------------------------------------------------------

void test_parse_remote_config_full() {
  RemoteConfig c;
  const char* json = R"({
    "config_version": 42,
    "default_printer": "01P00A123456789",
    "buzzer_enabled": false,
    "buzzer_low": true,
    "auto_ota": false,
    "dim_after_s": 45,
    "off_after_s": 300,
    "scan_cooldown_ms": 1500,
    "list_refresh_s": 30,
    "ota_check_hours": 12,
    "encoder_invert": true,
    "ota_now": true,
    "reboot_now": true,
    "hub_ip": "192.168.1.50"
  })";
  TEST_ASSERT_TRUE(parseRemoteConfig(json, c));
  TEST_ASSERT_EQUAL_UINT32(42, c.configVersion);
  TEST_ASSERT_EQUAL_STRING("01P00A123456789", c.defaultPrinter);
  TEST_ASSERT_FALSE(c.buzzerEnabled);
  TEST_ASSERT_TRUE(c.buzzerLow);
  TEST_ASSERT_FALSE(c.autoOta);
  TEST_ASSERT_EQUAL_UINT16(45, c.dimAfterS);
  TEST_ASSERT_EQUAL_UINT16(300, c.offAfterS);
  TEST_ASSERT_EQUAL_UINT16(1500, c.scanCooldownMs);
  TEST_ASSERT_EQUAL_UINT16(30, c.listRefreshS);
  TEST_ASSERT_EQUAL_UINT16(12, c.otaCheckHours);
  TEST_ASSERT_TRUE(c.encoderInvert);
  TEST_ASSERT_TRUE(c.otaNow);
  TEST_ASSERT_TRUE(c.rebootNow);
  TEST_ASSERT_EQUAL_STRING("192.168.1.50", c.hubIp);
}

void test_parse_remote_config_partial_keeps_defaults() {
  RemoteConfig c;
  TEST_ASSERT_TRUE(parseRemoteConfig(R"({"config_version": 7, "buzzer_enabled": false})", c));
  TEST_ASSERT_EQUAL_UINT32(7, c.configVersion);
  TEST_ASSERT_FALSE(c.buzzerEnabled);
  TEST_ASSERT_FALSE(c.buzzerLow);
  TEST_ASSERT_TRUE(c.autoOta);
  TEST_ASSERT_EQUAL_UINT16(120, c.dimAfterS);
  TEST_ASSERT_EQUAL_UINT16(600, c.offAfterS);
  TEST_ASSERT_EQUAL_UINT16(2500, c.scanCooldownMs);
  TEST_ASSERT_EQUAL_UINT16(60, c.listRefreshS);
  TEST_ASSERT_EQUAL_UINT16(24, c.otaCheckHours);
  TEST_ASSERT_FALSE(c.encoderInvert);
  TEST_ASSERT_FALSE(c.otaNow);
  TEST_ASSERT_FALSE(c.rebootNow);
  TEST_ASSERT_EQUAL_STRING("", c.defaultPrinter);
  TEST_ASSERT_EQUAL_STRING("", c.hubIp);
}

void test_parse_remote_config_clamping() {
  RemoteConfig c;
  TEST_ASSERT_TRUE(parseRemoteConfig(R"({
    "dim_after_s": 1,
    "off_after_s": 5,
    "scan_cooldown_ms": 100,
    "list_refresh_s": 1,
    "ota_check_hours": 0
  })", c));
  TEST_ASSERT_EQUAL_UINT16(10, c.dimAfterS);
  TEST_ASSERT_EQUAL_UINT16(30, c.offAfterS);
  TEST_ASSERT_EQUAL_UINT16(500, c.scanCooldownMs);
  TEST_ASSERT_EQUAL_UINT16(10, c.listRefreshS);
  TEST_ASSERT_EQUAL_UINT16(1, c.otaCheckHours);

  TEST_ASSERT_TRUE(parseRemoteConfig(R"({
    "dim_after_s": 9999,
    "off_after_s": 99999,
    "scan_cooldown_ms": 50000,
    "list_refresh_s": 2000,
    "ota_check_hours": 500
  })", c));
  TEST_ASSERT_EQUAL_UINT16(3600, c.dimAfterS);
  TEST_ASSERT_EQUAL_UINT16(7200, c.offAfterS);
  TEST_ASSERT_EQUAL_UINT16(10000, c.scanCooldownMs);
  TEST_ASSERT_EQUAL_UINT16(600, c.listRefreshS);
  TEST_ASSERT_EQUAL_UINT16(168, c.otaCheckHours);
}

void test_parse_remote_config_flags() {
  RemoteConfig c;
  TEST_ASSERT_TRUE(parseRemoteConfig(R"({"ota_now": true, "reboot_now": false})", c));
  TEST_ASSERT_TRUE(c.otaNow);
  TEST_ASSERT_FALSE(c.rebootNow);
  TEST_ASSERT_TRUE(parseRemoteConfig(R"({"ota_now": false, "reboot_now": true})", c));
  TEST_ASSERT_FALSE(c.otaNow);
  TEST_ASSERT_TRUE(c.rebootNow);
}

void test_parse_remote_config_malformed() {
  RemoteConfig c;
  c.configVersion = 99;
  c.dimAfterS = 200;
  TEST_ASSERT_FALSE(parseRemoteConfig(nullptr, c));
  TEST_ASSERT_FALSE(parseRemoteConfig("not json", c));
  TEST_ASSERT_FALSE(parseRemoteConfig("[1,2,3]", c));
  TEST_ASSERT_EQUAL_UINT32(99, c.configVersion);
  TEST_ASSERT_EQUAL_UINT16(200, c.dimAfterS);
}

int main(int, char**) {
  UNITY_BEGIN();
  RUN_TEST(test_parse_printers_basic);
  RUN_TEST(test_parse_printers_tolerant);
  RUN_TEST(test_parse_printers_rejects_bad_json);
  RUN_TEST(test_parse_printers_empty_list);
  RUN_TEST(test_parse_printers_caps_count);
  RUN_TEST(test_parse_slots_full);
  RUN_TEST(test_parse_slots_spool_without_name_uses_id);
  RUN_TEST(test_parse_slots_skips_unlabelled_and_rejects_bad);
  RUN_TEST(test_parse_slots_sixteen_units);
  RUN_TEST(test_parse_slots_caps_count);
  RUN_TEST(test_slot_contents);
  RUN_TEST(test_scan_body);
  RUN_TEST(test_scan_statuses);
  RUN_TEST(test_scan_status_on_error_codes);
  RUN_TEST(test_url_encode);
  RUN_TEST(test_join_url);
  RUN_TEST(test_button_short);
  RUN_TEST(test_button_hold_menu);
  RUN_TEST(test_button_hold_ota);
  RUN_TEST(test_button_debounce);
  RUN_TEST(test_menu_rotate_slots_wraps);
  RUN_TEST(test_menu_short_press_resends);
  RUN_TEST(test_menu_printer_list_pick);
  RUN_TEST(test_menu_pick_same_printer_just_closes);
  RUN_TEST(test_menu_hold_again_cancels_list);
  RUN_TEST(test_menu_ota_from_anywhere);
  RUN_TEST(test_menu_list_needs_printers);
  RUN_TEST(test_menu_list_times_out);
  RUN_TEST(test_find_printer);
  RUN_TEST(test_find_slot_by_label_survives_layout_change);
  RUN_TEST(test_marquee_short_text_static);
  RUN_TEST(test_marquee_long_text_scrolls);
  RUN_TEST(test_label_text_size);
  RUN_TEST(test_oversize_fields_truncated);
  RUN_TEST(test_truncation_keeps_utf8_whole);
  RUN_TEST(test_overlong_printer_id_skipped);
  RUN_TEST(test_oversize_list_rejected);
  RUN_TEST(test_unknown_fields_dropped);
  RUN_TEST(test_slot_cache_keeps_list_on_same_printer_failure);
  RUN_TEST(test_slot_cache_clears_on_other_printer_failure);
  RUN_TEST(test_slot_cache_empty_list_not_usable);
  RUN_TEST(test_lists_due_retries_fast_while_server_down);
  RUN_TEST(test_lists_due_normal_refresh_needs_screen);
  RUN_TEST(test_lists_due_survives_millis_wrap);
  RUN_TEST(test_dead_server_leaves_loop_responsive);
  RUN_TEST(test_retry_backs_off_and_caps);
  RUN_TEST(test_tag_gate_cooldown_for_same_tag);
  RUN_TEST(test_tag_gate_held_tag_does_not_post_after_refused_tap);
  RUN_TEST(test_tag_gate_missed_polls_do_not_count_as_lift);
  RUN_TEST(test_ota_sig_preimage_matches_publisher);
  RUN_TEST(test_wanted_label_prefers_saved);
  RUN_TEST(test_unit_dropping_out_briefly_keeps_selection);
  RUN_TEST(test_settings_parse_the_required_ones);
  RUN_TEST(test_settings_optional_ones);
  RUN_TEST(test_settings_refused_leave_the_old_ones);
  RUN_TEST(test_settings_wifi_password_length);
  RUN_TEST(test_compiled_settings_copied_again_when_they_change);
  RUN_TEST(test_compiled_hub_ip_is_copied_into_flash_but_a_stored_one_wins);
  RUN_TEST(test_settings_hub_ip_and_printer);
  RUN_TEST(test_settings_bad_hub_ip_and_printer_refused);
  RUN_TEST(test_parse_base);
  RUN_TEST(test_local_name_and_ipv4);
  RUN_TEST(test_hub_address_mdns_first);
  RUN_TEST(test_hub_address_falls_back_to_hub_ip);
  RUN_TEST(test_hub_address_old_behaviour_for_other_hosts);
  RUN_TEST(test_hub_addresses_fall_back_to_hub_ip_after_mdns);
  RUN_TEST(test_hub_addresses_cached_skips_the_lookup);
  RUN_TEST(test_hub_connect_budget_is_shared);
  RUN_TEST(test_mdns_starts_whenever_wifi_is_up);
  RUN_TEST(test_start_printer);
  RUN_TEST(test_boot_report_wifi_before_the_hub);
  RUN_TEST(test_boot_report_server_states);
  RUN_TEST(test_commands);
  RUN_TEST(test_line_reader_drops_cr_and_overlong_lines);
  RUN_TEST(test_hello_line);
  RUN_TEST(test_slot_remaining_grams_and_spool_info);
  RUN_TEST(test_unload_body_and_scan_unloaded);
  RUN_TEST(test_unload_offered_only_where_the_hub_allows_it);
  RUN_TEST(test_menu_quick_actions);
  RUN_TEST(test_parse_remote_config_full);
  RUN_TEST(test_parse_remote_config_partial_keeps_defaults);
  RUN_TEST(test_parse_remote_config_clamping);
  RUN_TEST(test_parse_remote_config_flags);
  RUN_TEST(test_parse_remote_config_malformed);
  RUN_TEST(test_command_ack_accepted_only_on_200);
  return UNITY_END();
}
