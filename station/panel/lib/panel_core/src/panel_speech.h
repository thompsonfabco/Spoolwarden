// Speech playback: the samples queued by the main loop, turned into stereo frames by the speech task with the volume
// applied, and faded out when the queue runs empty. No Arduino headers (host tests).
#pragma once
#include <atomic>
#include <stddef.h>
#include <stdint.h>
#include "panel_core.h"
#include "panel_ring.h"

namespace panel {

class Speech {
 public:
  std::atomic<uint8_t> volume{50};  // percent, from "V"

  // The main loop's side: one unsigned 8-bit sample. A full queue (1 s of audio) drops it.
  void push(uint8_t sample) { ring_.push(&sample, 1); }

  // The speech task's side: n frames of two 16-bit slots, both the same sample.
  void fill(int16_t *frames, size_t n) {
    for (size_t i = 0; i < n; i++) frames[2 * i] = frames[2 * i + 1] = next();
  }

 private:
  int16_t next() {
    uint8_t sample;
    if (ring_.pop(&sample, 1)) {
      idle_ = 0;
      return last_ = toPcm(sample, volume);
    }
    int16_t faded = fadeTowardSilence(last_, idle_);
    if (faded) idle_++;
    else last_ = 0;  // faded out: zeros from here on, which keep the amplifier settled between phrases
    return faded;
  }

  ByteRing<8192> ring_;  // samples waiting; the station keeps about 0.25 s queued
  int16_t last_ = 0;     // the last sample played from the queue
  uint32_t idle_ = 0;    // samples faded since the queue ran empty
};

}  // namespace panel
