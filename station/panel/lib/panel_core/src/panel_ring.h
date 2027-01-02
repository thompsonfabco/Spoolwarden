// The byte ring between two tasks: the Wi-Fi link's two directions and the speech samples. One task produces and one
// consumes, so the two positions are atomics and there is no lock. No Arduino headers (host tests).
#pragma once
#include <atomic>
#include <stddef.h>
#include <stdint.h>

namespace panel {

// Holds up to N - 1 bytes. push() is the producer's; peek(), drop(), pop() and clear() are the consumer's.
template <size_t N>
class ByteRing {
 public:
  size_t used() const { return span(tail_.load(std::memory_order_acquire), head_.load(std::memory_order_acquire)); }
  size_t room() const { return N - 1 - used(); }

  // All or nothing: false (nothing written) when n bytes do not fit.
  bool push(const uint8_t *p, size_t n) {
    if (n > room()) return false;
    size_t head = head_.load(std::memory_order_relaxed);
    for (size_t i = 0; i < n; i++, head = (head + 1) % N) data_[head] = p[i];
    head_.store(head, std::memory_order_release);  // publishes the bytes just written
    return true;
  }
  // Copies up to n bytes out without removing them; returns the count.
  size_t peek(uint8_t *p, size_t n) const {
    size_t tail = tail_.load(std::memory_order_relaxed);
    size_t have = span(tail, head_.load(std::memory_order_acquire));
    if (n > have) n = have;
    for (size_t i = 0; i < n; i++, tail = (tail + 1) % N) p[i] = data_[tail];
    return n;
  }
  void drop(size_t n) { tail_.store((tail_.load(std::memory_order_relaxed) + n) % N, std::memory_order_release); }
  size_t pop(uint8_t *p, size_t n) {
    n = peek(p, n);
    drop(n);
    return n;
  }
  void clear() { tail_.store(head_.load(std::memory_order_acquire), std::memory_order_release); }

 private:
  static size_t span(size_t tail, size_t head) { return head >= tail ? head - tail : N - tail + head; }

  std::atomic<size_t> head_{0};  // next byte to write; stored by the producer only
  std::atomic<size_t> tail_{0};  // next byte to read; stored by the consumer only
  uint8_t data_[N];              // the bytes
};

}  // namespace panel
