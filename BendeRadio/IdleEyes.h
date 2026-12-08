#pragma once
#include <cstdint>

// Visual-only state. Never changes activity, microphone, power or AI state.
namespace IdleEyes {
constexpr uint8_t sleepMotion = 1, idleScenes = 2;
struct Frame {
    bool visible = false;
    int8_t x = 3, y = 3;
    uint8_t leftLid = 0, rightLid = 0;
};
class Life {
    bool initialized_ = false, awake_ = true, waking_ = false, blinking_ = false;
    uint32_t wakeAt_ = 0, blinkAt_ = 0, sceneAt_ = 0, nextBlink_ = 0, nextScene_ = 0;
    uint32_t rng_ = 0x6d2b79f5u;
    uint8_t scene_ = 0, previousScene_ = 0;
    constexpr uint32_t random() {
        rng_ ^= rng_ << 13; rng_ ^= rng_ >> 17; rng_ ^= rng_ << 5;
        return rng_;
    }
    static constexpr bool due(uint32_t now, uint32_t deadline) { return int32_t(now-deadline) >= 0; }
public:
    constexpr void seed(uint32_t value) { rng_ = value ? value : 1; }
    constexpr Frame step(uint32_t now, bool awake, bool allowed, bool free,
                         uint32_t idleMs, uint32_t calmMs, uint8_t options) {
        if (!initialized_) {
            initialized_ = true; awake_ = awake;
            nextScene_ = now + 60000u + random()%80001u;
            nextBlink_ = now + 4000u + random()%4001u;
            waking_ = awake; wakeAt_ = now;
        }
        if (awake != awake_) {
            awake_ = awake; waking_ = awake; wakeAt_ = now;
            scene_ = 0; blinking_ = false;
        }
        if (!allowed) {
            waking_ = blinking_ = false; scene_ = 0;
            nextBlink_ = now + 4000u;
            nextScene_ = now + 60000u;
            return {};
        }
        if (!(options & sleepMotion)) waking_ = false;
        Frame f;
        if (!awake) {
            scene_ = 0; blinking_ = false;
            if (options & sleepMotion) { f.visible = true; f.y = 5; f.leftLid = f.rightLid = 4; }
            return f;
        }
        if (waking_) {
            const uint32_t t = now-wakeAt_;
            if (t < 1200u) {
                f.visible = true;
                f.leftLid = t < 600u ? uint8_t(4u-t/150u) : 0;
                f.rightLid = t < 450u ? 4 : t < 1050u ? uint8_t(4u-(t-450u)/150u) : 0;
                f.y = t < 750u ? 5 : 3;
                return f;
            }
            waking_ = false;
        }
        const bool drowsy = (options & sleepMotion) && calmMs >= 20000u &&
                            idleMs < calmMs && calmMs-idleMs <= 20000u;
        if (drowsy) {
            f.visible = true; f.y = 4;
            f.leftLid = f.rightLid = uint8_t(1u+(20000u-(calmMs-idleMs))/7000u);
        }
        if (!free || !(options & idleScenes) || drowsy || idleMs < 20000u) {
            scene_ = 0;
            nextScene_ = now + 60000u;
        } else {
            if (!scene_ && due(now, nextScene_)) {
                scene_ = uint8_t(1u+random()%3u);
                if (scene_ == previousScene_) scene_ = uint8_t(scene_%3u+1u);
                previousScene_ = scene_; sceneAt_ = now;
                nextScene_ = now + 60000u + random()%80001u;
            }
            if (scene_) {
                const uint32_t t = now-sceneAt_;
                if (t >= 4200u) scene_ = 0;
                else {
                    f.visible = true;
                    if (scene_ == 1) { // Examine something to each side; then return.
                        f.x = t < 600u ? 2 : t < 1700u ? 1 : t < 2300u ? 3 : t < 3500u ? 5 : 3;
                    } else if (scene_ == 2) { // Follow an imaginary fly, without flashing a dot.
                        constexpr int8_t xs[] = {3,4,5,4,2,1,2,3};
                        constexpr int8_t ys[] = {3,2,1,2,2,4,4,3};
                        const unsigned k = t/550u;
                        f.x = xs[k]; f.y = ys[k];
                    } else { // A short skeptical side glance.
                        f.x = t < 3200u ? 2 : 3;
                        f.leftLid = t < 3200u ? 1 : 0;
                        f.rightLid = t < 3200u ? 2 : 0;
                    }
                }
            }
        }
        if (free && ((options & idleScenes) || drowsy)) {
            if (!blinking_ && due(now,nextBlink_)) {
                blinking_ = true; blinkAt_ = now;
                nextBlink_ = now + (drowsy ? 5000u : 4000u) + random()%4001u;
            }
            if (blinking_) {
                const uint32_t t = now-blinkAt_, length = drowsy ? 1200u : 600u;
                if (t >= length) blinking_ = false;
                else {
                    const uint32_t half = length/2u;
                    const uint8_t lid = uint8_t((t < half ? t : length-t)*7u/half);
                    f.visible = true;
                    if (lid > f.leftLid) f.leftLid = lid;
                    if (lid > f.rightLid) f.rightLid = lid;
                }
            }
        } else blinking_ = false;
        return f;
    }
};
}
