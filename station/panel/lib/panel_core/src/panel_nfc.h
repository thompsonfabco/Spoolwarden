// The PN532 exchange as a state machine of short transactions (each well under 20 ms). A command goes out as a frame,
// the chip acknowledges it, and answers when done; the answer's ready bit is polled. Tags are polled with
// InListPassiveTarget and no retries (RFConfiguration), so the chip answers at once, tag or not. No Arduino headers.
#pragma once
#include <stdint.h>
#include "panel_i2c.h"
#include "pn532.h"

namespace panel {

class Nfc {
 public:
  static const uint32_t POLL_MS = 100;        // between tag polls
  static const uint32_t RETRY_MS = 5000;      // between looks for an absent reader
  static const uint32_t BOOT_RETRY_MS = 10;   // and during the look at boot
  static const uint32_t BOOT_LOOK_MS = 150;   // how long that look lasts

  explicit Nfc(I2cBus &bus) : bus_(bus) {}

  // Looks for the reader at boot, so that the first "NFC" line is true. Blocks up to BOOT_LOOK_MS.
  void lookAtBoot();
  // One pass: at most one write or one read. Returns a line for the station when there is one (valid until the next
  // call): "NFC ok" / "NFC none" when that changed, "TAG <hex>" for a tag; else null.
  const char *poll(uint32_t now);
  const char *state() const { return ok_ ? "NFC ok" : "NFC none"; }
  bool ok() const { return ok_; }  // set up and answering

 private:
  enum class Wait : uint8_t { Nothing, Ack, Answer };            // what is awaited from the chip
  enum Step : uint8_t { CONFIGURE_SAM, CONFIGURE_RF, LIST_TAGS };  // the commands, in order; the last one repeats

  const char *send(uint32_t now);
  const char *receive(uint32_t now);
  const char *answered(const uint8_t *data, uint8_t n, uint32_t now);
  const char *retry(uint32_t now, uint32_t ms);
  const char *fail(uint32_t now);

  I2cBus &bus_;  // the bus the reader is on
  TagGate gate_;                 // once per presentation
  Wait wait_ = Wait::Nothing;    // what is awaited
  Step step_ = CONFIGURE_SAM;    // the command in progress
  uint8_t fails_ = 0;            // exchanges failed in a row while the reader was fine
  bool nacked_ = false;          // the chip did not take the last write: it may need a few ms (UM0701 6.2.4)
  bool ok_ = false;              // set up and answering
  uint32_t due_ = 0;             // when the next pass does something
  uint32_t deadline_ = 0;        // when the awaited thing is given up
  uint32_t retryMs_ = RETRY_MS;  // between looks for an absent reader
  char tag_[32] = "";            // the "TAG" line
};

}  // namespace panel
