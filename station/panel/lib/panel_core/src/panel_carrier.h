// What is read from one carrier (USB, or the Wi-Fi link): command lines, and the raw speech bytes that follow an
// "A <n>" line. No Arduino headers (host tests).
#pragma once
#include <stdint.h>
#include "panel_cfg.h"

namespace panel {

static const uint32_t AUDIO_GAP_MS = 500;  // a speech block that gets no byte for this long is given up

struct Carrier {
  // None: the byte was taken, nothing to do. Line: reader.buf holds a line. TooLong: a line over MAX_LINE ended.
  // Audio: the byte is a speech sample.
  enum Event : uint8_t { None, Line, TooLong, Audio };

  LineReader reader;       // the line being collected
  uint16_t audioLeft = 0;  // speech bytes still to come
  uint32_t audioAt = 0;    // when the "A" line or the latest speech byte was taken

  void expectAudio(uint16_t n, uint32_t now) {
    audioLeft = n;
    audioAt = now;
  }
  Event feed(char c, uint32_t now) {
    if (audioLeft) {
      audioLeft--;
      audioAt = now;
      return Audio;
    }
    switch (reader.feed(c)) {
      case LineReader::Line: return Line;
      case LineReader::TooLong: return TooLong;
      default: return None;
    }
  }
  // Call only when no byte is waiting: a pass that ran late then reads what queued up before it judges the gap.
  void expire(uint32_t now) {
    if (audioLeft && now - audioAt >= AUDIO_GAP_MS) audioLeft = 0;
  }
};

}  // namespace panel
