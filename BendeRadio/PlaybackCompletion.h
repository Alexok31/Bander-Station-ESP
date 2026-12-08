#pragma once
#include <cstddef>
#include <cstdint>

namespace BenderPlayback {
// PCM can request ownership while the main loop is still opening I2S.
// Once opening/ownership exists that request is already being fulfilled.
constexpr bool needsSpeaker(bool requested, bool ownsSpeaker, bool taking) {
    return requested && !ownsSpeaker && !taking;
}
// Completion must not depend on the speaker task's prebuffer/primed state:
// a temporary underrun can unprime it before response.done arrives.
struct State {
    bool ownsSpeaker, taking, idle, speaking, waiting, debug, inFlight;
    size_t queuedBytes;
    uint32_t now, lastInputMs, lastOutputMs;
};
constexpr bool readyToRelease(const State& s) {
    return s.ownsSpeaker && !s.taking && s.idle && !s.speaking && !s.waiting &&
        !s.debug && !s.inFlight && s.queuedBytes == 0 &&
        (!s.lastInputMs || uint32_t(s.now-s.lastInputMs) >= 800u) &&
        (!s.lastOutputMs || uint32_t(s.now-s.lastOutputMs) >= 350u);
}
}
