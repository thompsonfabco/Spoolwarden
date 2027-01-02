#include "panel_nfc.h"
#include <stdio.h>

namespace panel {

// A command and its arguments.
struct Pn532Command {
  uint8_t bytes[5];  // command code, then arguments
  uint8_t n;         // how many of them
};
static const Pn532Command COMMANDS[] = {  // one per exchange step, in order
    {{0x14, 0x01, 0x00, 0x01}, 4},        // SAMConfiguration: normal mode
    {{0x32, 0x05, 0xFF, 0x01, 0x00}, 5},  // RFConfiguration: no passive activation retries
    {{0x4A, 0x01, 0x00}, 3},              // InListPassiveTarget: one target, 106 kbps type A
};

void Nfc::lookAtBoot() {
  retryMs_ = BOOT_RETRY_MS;
  for (uint32_t end = bus_.now() + BOOT_LOOK_MS; !ok_ && (int32_t)(bus_.now() - end) < 0; bus_.wait(2)) poll(bus_.now());
  retryMs_ = RETRY_MS;
}

const char *Nfc::poll(uint32_t now) {
  if ((int32_t)(now - due_) < 0) return nullptr;
  return wait_ == Wait::Nothing ? send(now) : receive(now);
}

// Comes back in `ms`, unless the awaited thing's time is up.
const char *Nfc::retry(uint32_t now, uint32_t ms) {
  if ((int32_t)(now - deadline_) >= 0) return fail(now);
  due_ = now + ms;
  return nullptr;
}

const char *Nfc::send(uint32_t now) {
  uint8_t frame[16];
  uint8_t n = pn532Frame(frame, COMMANDS[step_].bytes, COMMANDS[step_].n);
  if (!bus_.write(PN532_ADDR, frame, n)) {
    if (!nacked_) {  // a few ms of grace before it counts
      nacked_ = true;
      deadline_ = now + 10;
    }
    return retry(now, 2);
  }
  nacked_ = false;
  wait_ = Wait::Ack;
  due_ = now + 3;
  deadline_ = now + 100;
  return nullptr;
}

const char *Nfc::receive(uint32_t now) {
  uint8_t r[64];  // status + the largest tag answer that is read; a longer ATS is clipped, not a failure
  bool ack = wait_ == Wait::Ack;
  if (!bus_.read(PN532_ADDR, r, ack ? 7 : sizeof r)) return retry(now, 3);
  if (ack) {
    if (!pn532IsAck(r)) return retry(now, 5);
    wait_ = Wait::Answer;
    due_ = now + 10;
    deadline_ = now + 100;
    return nullptr;
  }
  if (!pn532Ready(r)) return retry(now, 10);
  uint8_t n = 0;
  bool clipped;
  const uint8_t *data = pn532Answer(r, sizeof r - 1, (uint8_t)(COMMANDS[step_].bytes[0] + 1), n, &clipped);
  return data ? answered(data, n, now) : fail(now);
}

const char *Nfc::answered(const uint8_t *data, uint8_t n, uint32_t now) {
  fails_ = 0;
  wait_ = Wait::Nothing;
  due_ = now + 3;
  if (step_ != LIST_TAGS) {
    step_ = (Step)(step_ + 1);
    if (step_ != LIST_TAGS) return nullptr;
    ok_ = true;  // set up
    return state();
  }
  due_ = now + POLL_MS;
  uint8_t uid[10], len;
  if (!pn532Uid(data, n, uid, len) || !gate_.report(uid, len, now)) return nullptr;
  char hex[21];
  pn532Hex(uid, len, hex);
  snprintf(tag_, sizeof tag_, "TAG %s", hex);
  return tag_;
}

// An exchange failed. A reader that was fine gets two more tries; then it counts as gone and is set up from the start.
const char *Nfc::fail(uint32_t now) {
  static const uint8_t CANCEL[6] = {0x00, 0x00, 0xFF, 0x00, 0xFF, 0x00};  // an ACK frame aborts the chip's command
  bus_.write(PN532_ADDR, CANCEL, sizeof CANCEL);
  wait_ = Wait::Nothing;
  nacked_ = false;
  if (ok_ && ++fails_ < 3) {
    due_ = now + POLL_MS;
    return nullptr;
  }
  bool was = ok_;
  ok_ = false;
  step_ = CONFIGURE_SAM;
  fails_ = 0;
  due_ = now + retryMs_;
  return was ? state() : nullptr;
}

}  // namespace panel
