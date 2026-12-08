#include "../BendeRadio/AudioWriteBudget.h"
#include <cassert>
#include <cstdio>
#include <cstring>
#include <initializer_list>

int main() {
    const uint8_t input[]{1,2,3,4,5,6,7,8};
    uint8_t output[8]{};
    uint32_t now = 0;
    size_t written = 0;
    auto clock = [&] { return now; };
    auto yield = [&] { ++now; };
    // Normal short writes preserve every byte, in order.
    assert(AudioWriteBudget::writeAll(input, sizeof(input), 80,
        [&](const uint8_t* p, size_t n, uint32_t timeout) {
            assert(timeout && timeout <= 20); now += 2;
            const size_t count = n < 3 ? n : 3;
            memcpy(output + written, p, count); written += count; return count;
        }, clock, yield));
    assert(memcmp(input, output, sizeof(input)) == 0);
    // A stopped DMA must not retry for seconds; clock rollover is also bounded.
    for (uint32_t start : {0u, UINT32_MAX - 30u}) {
        now = start;
        assert(!AudioWriteBudget::writeAll(input, sizeof(input), 80,
            [&](const uint8_t*, size_t, uint32_t timeout) {
                assert(timeout && timeout <= 20); now += timeout; return size_t(0);
            }, clock, yield));
        assert(uint32_t(now - start) <= 81u);
    }
    // Occasional progress does not restart the deadline.
    now = 0;
    assert(!AudioWriteBudget::writeAll(input, sizeof(input), 50,
        [&](const uint8_t*, size_t, uint32_t timeout) {
            now += timeout; return size_t(1);
        }, clock, yield));
    assert(now == 50);
    // No budget must never become the driver's infinite (zero) timeout.
    now = 0;
    assert(!AudioWriteBudget::writeAll(input, sizeof(input), 0,
        [&](const uint8_t*, size_t, uint32_t) { assert(false); return size_t(0); }, clock, yield));
    puts("Audio write deadline: partial writes, stalled DMA, progress, zero budget, rollover passed");
}
