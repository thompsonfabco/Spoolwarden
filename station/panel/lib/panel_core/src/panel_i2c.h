// The I2C bus as the air sensor and the NFC reader use it. No Arduino headers: src/panel_wire.h supplies it over Wire,
// the host tests a fake bus with the chips behind it.
#pragma once
#include <stddef.h>
#include <stdint.h>

namespace panel {

struct I2cBus {
  virtual ~I2cBus() {}
  // One write of n bytes (n == 0: only asks whether the address answers); false when it was not acknowledged.
  // stop == false keeps the bus for the read that follows.
  virtual bool write(uint8_t addr, const uint8_t *data, size_t n, bool stop = true) = 0;
  virtual bool read(uint8_t addr, uint8_t *data, size_t n) = 0;  // true only when all n bytes came
  virtual uint32_t now() = 0;                                    // ms, wraps at 2^32
  virtual void wait(uint32_t ms) = 0;                            // blocks; only for a chip's start-up
};

}  // namespace panel
