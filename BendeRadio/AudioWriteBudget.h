#pragma once
#include <cstddef>
#include <cstdint>

namespace AudioWriteBudget {
// A partial write must not restart the deadline. Never pass zero as the
// driver's timeout: Audio::i2sWriteRaw interprets that as an infinite wait.
template<class Write, class Clock, class Yield>
bool writeAll(const uint8_t* data, size_t bytes, uint32_t budgetMs,
              Write write, Clock clock, Yield yield) {
    const uint32_t start = clock();
    size_t sent = 0;
    while (sent < bytes) {
        const uint32_t elapsed = uint32_t(clock() - start);
        if (elapsed >= budgetMs) return false;
        const uint32_t left = budgetMs - elapsed;
        const size_t n = write(data + sent, bytes - sent, left < 20u ? left : 20u);
        if (n > bytes - sent) return false;
        sent += n;
        if (!n) yield();
    }
    return true;
}
}
