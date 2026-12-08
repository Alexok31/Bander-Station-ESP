#pragma once
#include <cstdint>

namespace WakeDecision {
// Runtime 9 measured 235-258 ms per 200 ms of audio on the assembled device.
// DSP itself costs about half the audio duration, with another 140-150 ms for
// Invoke. A 300 ms hop leaves almost no headroom; 400 ms sustains the stream.
// Keep EVERY PCM sample / DSP frame; only space out frozen-model invocations.
constexpr uint32_t featureStepMs = 100;
constexpr uint32_t intervalMs = 400;
// Keep two confirmations and the learned threshold. All four cadence phases
// retain the previous decisions on the 37 recorded holdout clips.
constexpr uint32_t confirmations = 2;
constexpr uint32_t refractoryMs = 2000;
constexpr float threshold = .25f;
static_assert(intervalMs % featureStepMs == 0, "Decisions must align to feature snapshots");

class Cadence {
public:
    void reset() { steps_ = 0; }
    bool advance() {
        if (++steps_ < intervalMs / featureStepMs) return false;
        steps_ = 0; return true;
    }
private: uint32_t steps_ = 0;
};

class Trigger {
public:
    void reset() { hits_ = cooldown_ = 0; }
    bool step(float score) {
        if (cooldown_) { --cooldown_; hits_ = 0; return false; }
        hits_ = score >= threshold ? hits_ + 1 : 0;
        if (hits_ < confirmations) return false;
        hits_ = 0;
        cooldown_ = (refractoryMs + intervalMs - 1) / intervalMs;
        return true;
    }
private: uint32_t hits_ = 0, cooldown_ = 0;
};
}
