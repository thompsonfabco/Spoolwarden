// The NFC reader's exchange over a fake PN532: the set-up commands and their bytes (UM0701), answers that are late,
// missing or too long, when the reader counts as gone, and one "TAG" line per presentation.
#include "../fakes.h"
#include "panel_nfc.h"

using namespace panel;

void setUp() {}
void tearDown() {}

#define BYTES(s) std::string(s, sizeof(s) - 1)  // a literal with its NULs

// The frames on the wire, worked out by hand: 00 00 FF LEN LCS D4 command... DCS 00.
static const std::string SAM = BYTES("\x00\x00\xff\x05\xfb\xd4\x14\x01\x00\x01\x16\x00");  // SAMConfiguration
static const std::string RF = BYTES("\x00\x00\xff\x06\xfa\xd4\x32\x05\xff\x01\x00\xf5\x00");  // RFConfiguration
static const std::string LIST = BYTES("\x00\x00\xff\x04\xfc\xd4\x4a\x01\x00\xe1\x00");  // InListPassiveTarget
static const std::string ABORT = BYTES("\x00\x00\xff\x00\xff\x00");  // the host's ACK frame

struct FakePn532 : FakeChip {
  std::vector<std::string> frames;  // every frame taken
  std::vector<uint32_t> frameAt;    // when each was taken
  std::vector<uint32_t> tries;      // when each write was tried, taken or not
  std::vector<uint32_t> readAt;     // when each read was made
  uint8_t muteCommand = 0;          // this command is acknowledged and never answered; 0: none
  bool booting = false;             // it is still starting up: it takes nothing before awakeFrom
  uint32_t awakeFrom = 0;           // when it is up
  int nacks = 0;                    // writes it will not acknowledge next
  int mute = 0;                     // commands it acknowledges and then says nothing about
  int broken = 0;                   // answers that arrive with a wrong checksum
  int noAck = 0;                    // commands whose ACK never comes
  uint32_t ackMs = 1;               // from the command to its ACK
  uint32_t answerMs = 1;            // from the ACK to the answer
  std::string uid;                  // the tag in the field; "" none
  std::string ats;                  // what that tag sends after its id
  int stage = 0;                    // 1: the ACK is next, 2: the answer
  uint8_t command = 0;              // the command in hand
  uint32_t readyAt = 0;             // when the next read has something

  bool write(const uint8_t *d, size_t n, uint32_t now) override {
    tries.push_back(now);
    if (booting && (int32_t)(now - awakeFrom) < 0) return false;
    if (nacks > 0) {
      nacks--;
      return false;
    }
    std::string f((const char *)d, n);
    frames.push_back(f);
    frameAt.push_back(now);
    stage = 0;
    if (f == ABORT || n < 8) return true;
    command = d[6];
    if (noAck > 0) {
      noAck--;
      return true;
    }
    stage = 1;
    readyAt = now + ackMs;
    return true;
  }
  bool read(uint8_t *d, size_t n, uint32_t now) override {
    readAt.push_back(now);
    std::string r(1, '\0');  // not ready
    if (stage && (int32_t)(now - readyAt) >= 0) {
      r = BYTES("\x01");
      if (stage == 1) {
        r += ABORT;  // the ACK frame has the same bytes
        stage = 2;
        readyAt = now + answerMs;
        if (mute > 0) {
          mute--;
          stage = 0;
        }
        if (command == muteCommand) stage = 0;
      } else {
        r += answer();
        stage = 0;
      }
    }
    r.resize(n, '\0');
    memcpy(d, r.data(), n);
    return true;
  }
  std::string answer() {
    std::string body;
    body += (char)0xD5;
    body += (char)(command + 1);
    if (command == 0x4A) {
      if (uid.empty()) {
        body += '\0';  // no target
      } else {
        body += BYTES("\x01\x01\x00\x04\x20");
        body += (char)uid.size();
        body += uid + ats;
      }
    }
    uint8_t sum = 0;
    for (char c : body) sum = (uint8_t)(sum + (uint8_t)c);
    std::string f = BYTES("\x00\x00\xff");
    f += (char)body.size();
    f += (char)(0x100 - body.size());
    f += body;
    f += (char)(0x100 - sum + (broken > 0 ? 1 : 0));
    f += '\0';
    if (broken > 0) broken--;
    return f;
  }
  int count(const std::string &f) const {
    int n = 0;
    for (const auto &x : frames) n += x == f;
    return n;
  }
};

// The reader under test; 1 ms a pass.
struct Rig {
  FakeBus bus;                     // clock and bus
  FakePn532 chip;                  // the reader
  Nfc nfc{bus};                    // under test
  std::vector<std::string> lines;  // every line for the station
  std::vector<uint32_t> times;     // when each came
  int mostCalls = 0;               // the most bus calls one pass made

  Rig() { bus.chips[0x24] = &chip; }
  void pass() {
    const int before = bus.calls;
    const char *line = nfc.poll(bus.t);
    if (bus.calls - before > mostCalls) mostCalls = bus.calls - before;
    if (line) {
      lines.push_back(line);
      times.push_back(bus.t);
    }
  }
  void run(uint32_t ms) {
    for (uint32_t i = 0; i < ms; i++) {
      bus.t++;
      pass();
    }
  }
  // The lines a run of `ms` added, joined.
  std::string next(uint32_t ms) {
    const size_t before = lines.size();
    run(ms);
    std::string all;
    for (size_t i = before; i < lines.size(); i++) all += lines[i] + ";";
    return all;
  }
  void setUpReader() {
    TEST_ASSERT_EQUAL_STRING("NFC ok;", next(200).c_str());
    TEST_ASSERT_TRUE(nfc.ok());
  }
  void walkTo(uint32_t t) {
    while (t - bus.t > 2000) {
      uint32_t left = t - bus.t - 1000;
      bus.t += left > 0x40000000u ? 0x40000000u : left;
      run(1000);
    }
  }
};

static void test_set_up_order_and_bytes() {
  Rig r;
  TEST_ASSERT_EQUAL_STRING("NFC none", r.nfc.state());
  TEST_ASSERT_FALSE(r.nfc.ok());
  r.setUpReader();
  TEST_ASSERT_EQUAL_STRING("NFC ok", r.nfc.state());
  r.run(400);
  TEST_ASSERT_TRUE(r.chip.frames.size() >= 5);
  TEST_ASSERT_TRUE(r.chip.frames[0] == SAM);
  TEST_ASSERT_TRUE(r.chip.frames[1] == RF);
  for (size_t i = 2; i < r.chip.frames.size(); i++) TEST_ASSERT_TRUE(r.chip.frames[i] == LIST);
  for (size_t i = 3; i < r.chip.frames.size(); i++)
    TEST_ASSERT_UINT32_WITHIN(15, 115, r.chip.frameAt[i] - r.chip.frameAt[i - 1]);  // a poll every 100 ms
  TEST_ASSERT_EQUAL(1, r.mostCalls);
  TEST_ASSERT_EQUAL(1, r.lines.size());  // no tag, nothing more to say
  TEST_ASSERT_EQUAL(0, r.bus.waited);
}

static void test_no_answer_is_looked_for_every_5_s() {
  Rig r;
  r.chip.present = false;
  r.run(1);
  r.run(100);
  TEST_ASSERT_EQUAL(0, r.lines.size());
  TEST_ASSERT_EQUAL_STRING("NFC none", r.nfc.state());
  const int calls = r.bus.calls;
  r.run(4800);
  TEST_ASSERT_EQUAL(calls, r.bus.calls);  // quiet between looks
  r.run(200);
  TEST_ASSERT_TRUE(r.bus.calls > calls);
}

static void test_plugging_in_later() {
  Rig r;
  r.chip.present = false;
  r.run(20000);
  r.chip.present = true;
  TEST_ASSERT_EQUAL_STRING("NFC ok;", r.next(5100).c_str());
  TEST_ASSERT_TRUE(r.chip.frames.at(0) == SAM || r.chip.frames.at(0) == ABORT);
}

static void test_a_write_not_taken_is_tried_again_at_once() {
  Rig r;
  r.setUpReader();
  for (int i = 0; i < 4; i++) {
    r.chip.nacks = 3;
    r.run(200);
    TEST_ASSERT_EQUAL(0, r.chip.nacks);
  }
  TEST_ASSERT_EQUAL(0, r.chip.count(ABORT));  // it never counted as a failure
  TEST_ASSERT_EQUAL(1, r.lines.size());
  Rig boot;  // the same during the set-up
  boot.chip.nacks = 3;
  TEST_ASSERT_EQUAL_STRING("NFC ok;", boot.next(200).c_str());
}

static void test_a_late_ack_and_a_late_answer() {
  Rig r;
  r.chip.ackMs = 60;
  r.chip.answerMs = 70;
  TEST_ASSERT_EQUAL_STRING("NFC ok;", r.next(600).c_str());
  r.chip.uid = BYTES("\x04\x11\x22\x33");
  TEST_ASSERT_EQUAL_STRING("TAG 04112233;", r.next(600).c_str());
  TEST_ASSERT_EQUAL(0, r.chip.count(ABORT));
}

// A reader that was fine gets two more tries; the third failure in a row is reported and the set-up starts over.
static void test_three_failures() {
  for (int kind = 0; kind < 3; kind++) {
    Rig r;
    r.setUpReader();
    int &fault = kind == 0 ? r.chip.noAck : kind == 1 ? r.chip.mute : r.chip.broken;
    fault = 2;
    r.run(1000);
    TEST_ASSERT_EQUAL_MESSAGE(0, fault, at("fault not used", kind));
    TEST_ASSERT_EQUAL_MESSAGE(2, r.chip.count(ABORT), at("each failure aborts the command", kind));
    fault = 2;  // a success came between: two more are still fine
    r.run(1000);
    TEST_ASSERT_EQUAL_MESSAGE(1, r.lines.size(), at("gave up early", kind));
    TEST_ASSERT_TRUE(r.nfc.ok());
    fault = 3;
    TEST_ASSERT_EQUAL_STRING_MESSAGE("NFC none;", r.next(1000).c_str(), at("third", kind));
    TEST_ASSERT_FALSE(r.nfc.ok());
    const size_t before = r.chip.frames.size();
    TEST_ASSERT_EQUAL_STRING("NFC ok;", r.next(5200).c_str());
    TEST_ASSERT_TRUE(r.chip.frames.at(before) == SAM);
    TEST_ASSERT_TRUE(r.chip.frames.at(before + 1) == RF);
  }
}

static void test_unplugged_is_reported_once() {
  Rig r;
  r.setUpReader();
  r.chip.present = false;
  TEST_ASSERT_EQUAL_STRING("NFC none;", r.next(1000).c_str());
  TEST_ASSERT_EQUAL_STRING("", r.next(30000).c_str());
  r.chip.present = true;
  TEST_ASSERT_EQUAL_STRING("NFC ok;", r.next(5200).c_str());
}

static void test_a_failed_set_up_is_not_ok() {
  Rig r;
  r.chip.broken = 1;
  r.run(100);
  TEST_ASSERT_FALSE(r.nfc.ok());
  TEST_ASSERT_EQUAL(0, r.lines.size());
  TEST_ASSERT_EQUAL_STRING("NFC ok;", r.next(5100).c_str());
}

static void test_a_tag_once_per_presentation() {
  Rig r;
  r.setUpReader();
  r.chip.uid = BYTES("\x04\xa1\xb2\xc3\xd4\xe5\xf6");
  TEST_ASSERT_EQUAL_STRING("TAG 04a1b2c3d4e5f6;", r.next(3000).c_str());  // held for 3 s
  r.chip.uid = "";
  r.run(600);
  r.chip.uid = BYTES("\x04\xa1\xb2\xc3\xd4\xe5\xf6");
  TEST_ASSERT_EQUAL_STRING("", r.next(500).c_str());  // off the field for under 1 s
  r.chip.uid = "";
  r.run(1200);
  r.chip.uid = BYTES("\x04\xa1\xb2\xc3\xd4\xe5\xf6");
  TEST_ASSERT_EQUAL_STRING("TAG 04a1b2c3d4e5f6;", r.next(500).c_str());
  r.chip.uid = BYTES("\xde\xad\xbe\xef");  // another tag: at once
  TEST_ASSERT_EQUAL_STRING("TAG deadbeef;", r.next(300).c_str());
  r.chip.uid = BYTES("\x00\x01\x02\x03\x04\x05\x06\x07\x08\x09");
  TEST_ASSERT_EQUAL_STRING("TAG 00010203040506070809;", r.next(300).c_str());
  r.chip.uid = "";
  r.run(1200);
  r.chip.broken = 1;  // a damaged answer is not a tag: it is read again
  r.chip.uid = BYTES("\x09\x08\x07\x06\x05\x04\x03\x02\x01\x00");
  TEST_ASSERT_EQUAL_STRING("TAG 09080706050403020100;", r.next(500).c_str());
  TEST_ASSERT_EQUAL(1, r.chip.count(ABORT));
}

// A card with a long ATS sends more than is read: its id is still reported and the reader stays fine.
static void test_a_clipped_answer() {
  Rig r;
  r.setUpReader();
  r.chip.uid = BYTES("\x04\x01\x02\x03\x04\x05\x06");
  r.chip.ats = std::string(80, 'x');
  TEST_ASSERT_EQUAL_STRING("TAG 04010203040506;", r.next(2000).c_str());
  TEST_ASSERT_TRUE(r.nfc.ok());
  TEST_ASSERT_EQUAL(0, r.chip.count(ABORT));
}

static void test_the_look_at_boot() {
  for (uint32_t wake : {0u, 40u, 90u}) {  // ms after power-up until the chip answers
    Rig r;
    r.chip.booting = true;
    r.chip.awakeFrom = r.bus.t + wake;
    const uint32_t from = r.bus.t;
    r.nfc.lookAtBoot();
    TEST_ASSERT_TRUE_MESSAGE(r.nfc.ok(), at("awake after", wake));
    TEST_ASSERT_EQUAL_STRING("NFC ok", r.nfc.state());
    TEST_ASSERT_TRUE(r.bus.t - from <= Nfc::BOOT_LOOK_MS);
  }
  Rig none;
  none.chip.present = false;
  const uint32_t from = none.bus.t;
  none.nfc.lookAtBoot();
  TEST_ASSERT_FALSE(none.nfc.ok());
  TEST_ASSERT_UINT32_WITHIN(5, Nfc::BOOT_LOOK_MS, none.bus.t - from);
  // afterwards the looks are 5 s apart again
  none.run(100);
  const int calls = none.bus.calls;
  none.run(4800);
  TEST_ASSERT_EQUAL(calls, none.bus.calls);
  none.run(300);
  TEST_ASSERT_TRUE(none.bus.calls > calls);
}

// With a chip that is ready at once: 3 ms to the ACK, 10 ms to the answer, 3 ms to the next command.
static void test_the_waits_between_the_steps() {
  Rig r;
  r.chip.ackMs = r.chip.answerMs = 0;
  r.setUpReader();
  TEST_ASSERT_EQUAL_UINT32(3, r.chip.readAt.at(0) - r.chip.frameAt.at(0));
  TEST_ASSERT_EQUAL_UINT32(10, r.chip.readAt.at(1) - r.chip.readAt.at(0));
  TEST_ASSERT_EQUAL_UINT32(3, r.chip.frameAt.at(1) - r.chip.readAt.at(1));
  TEST_ASSERT_EQUAL_UINT32(3, r.chip.frameAt.at(2) - r.chip.readAt.at(3));
}

// A chip that is not ready yet is not asked again on the next pass, and a failed exchange is not repeated at once.
static void test_the_waits_before_asking_again() {
  Rig slow;
  slow.chip.ackMs = 20;
  slow.chip.answerMs = 35;
  slow.setUpReader();
  const std::vector<uint32_t> &reads = slow.chip.readAt;
  TEST_ASSERT_EQUAL_UINT32(5, reads.at(1) - reads.at(0));  // no ACK yet
  size_t ack = 0;
  while (reads.at(ack) - slow.chip.frameAt.at(0) < 20) ack++;
  TEST_ASSERT_EQUAL_UINT32(10, reads.at(ack + 2) - reads.at(ack + 1));  // no answer yet

  Rig nack;
  nack.chip.nacks = 2;
  nack.setUpReader();
  TEST_ASSERT_EQUAL_UINT32(2, nack.chip.tries.at(1) - nack.chip.tries.at(0));
  TEST_ASSERT_EQUAL_UINT32(2, nack.chip.tries.at(2) - nack.chip.tries.at(1));

  Rig bad;
  bad.setUpReader();
  bad.chip.broken = 1;
  const size_t from = bad.chip.frames.size();
  bad.run(500);
  size_t abort = from;
  while (bad.chip.frames.at(abort) != ABORT) abort++;
  TEST_ASSERT_EQUAL_UINT32(Nfc::POLL_MS, bad.chip.frameAt.at(abort + 1) - bad.chip.frameAt.at(abort));
}

// "NFC ok" only once both set-up commands were answered.
static void test_not_ok_before_the_set_up_is_over() {
  Rig r;
  r.chip.muteCommand = 0x32;  // RFConfiguration
  TEST_ASSERT_EQUAL_STRING("", r.next(1000).c_str());
  TEST_ASSERT_FALSE(r.nfc.ok());
  TEST_ASSERT_TRUE(r.chip.count(RF) > 0);
}

static void test_across_the_clock_wrap() {
  Rig r;
  r.setUpReader();
  r.walkTo(0xFFFFFFFFu - 1500);
  r.chip.uid = BYTES("\x01\x02\x03\x04");
  TEST_ASSERT_EQUAL_STRING("TAG 01020304;", r.next(3000).c_str());  // one line although the clock wrapped
  TEST_ASSERT_TRUE_MESSAGE(r.bus.t < 10000, "the clock did not wrap");
  for (uint32_t shift = 0; shift < 113; shift += 23) {  // the wrap meets the exchange at different points
    r.walkTo(0xFFFFFFFFu - 1500 - shift);
    const size_t polls = r.chip.frames.size();
    r.run(3000);
    TEST_ASSERT_TRUE_MESSAGE(r.bus.t < 10000, "the clock did not wrap again");
    TEST_ASSERT_TRUE(r.chip.frames.size() > polls + 20);
    for (size_t i = polls + 1; i < r.chip.frames.size(); i++)  // the same spacing through the wrap
      TEST_ASSERT_UINT32_WITHIN(15, 115, r.chip.frameAt[i] - r.chip.frameAt[i - 1]);
  }
  r.chip.uid = "";
  r.walkTo(0xFFFFFFFFu - 100);
  r.chip.present = false;  // gone before the wrap, back after it
  TEST_ASSERT_EQUAL_STRING("NFC none;", r.next(1000).c_str());
  r.chip.present = true;
  TEST_ASSERT_EQUAL_STRING("NFC ok;", r.next(5200).c_str());
}

int main() {
  UNITY_BEGIN();
  RUN_TEST(test_set_up_order_and_bytes);
  RUN_TEST(test_no_answer_is_looked_for_every_5_s);
  RUN_TEST(test_plugging_in_later);
  RUN_TEST(test_a_write_not_taken_is_tried_again_at_once);
  RUN_TEST(test_a_late_ack_and_a_late_answer);
  RUN_TEST(test_three_failures);
  RUN_TEST(test_unplugged_is_reported_once);
  RUN_TEST(test_a_failed_set_up_is_not_ok);
  RUN_TEST(test_a_tag_once_per_presentation);
  RUN_TEST(test_a_clipped_answer);
  RUN_TEST(test_the_look_at_boot);
  RUN_TEST(test_the_waits_between_the_steps);
  RUN_TEST(test_the_waits_before_asking_again);
  RUN_TEST(test_not_ok_before_the_set_up_is_over);
  RUN_TEST(test_across_the_clock_wrap);
  return UNITY_END();
}
