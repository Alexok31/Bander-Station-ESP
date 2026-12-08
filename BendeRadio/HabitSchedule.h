#pragma once
#include <cstdint>
namespace BenderHabits {
// Mode 0 off, 1 rare, 2 frequent. No backlog and no activity/sleep timer reset.
struct Schedule {
    uint32_t since = 0, interval = 0, activity = 0;
    bool initialized = false, calmSoundPlayed = false;
    int last = -1;
    constexpr int choose(uint32_t random) {
        // Stable playback slots: user's burp, whistle and spoken catchphrase.
        constexpr int clips[] = {0, 1, 4};
        unsigned index = random % 3;
        if (clips[index] == last) index = (index + 1) % 3;
        return last = clips[index];
    }
    constexpr int step(uint32_t now, uint32_t lastActivity, uint32_t calmMs, bool allowed,
             uint8_t mode, uint8_t /*roughness*/, uint32_t random) {
        if (!initialized || activity != lastActivity) {
            activity = lastActivity; calmSoundPlayed = false;
        }
        if (!initialized) { initialized = true; since = now; }
        if (!interval) interval = mode == 2 ? 180000u + random % 120001u : 600000u + random % 600001u;
        if (!mode) { since = now; calmSoundPlayed = true; return -1; }
        const uint32_t idle = uint32_t(now - lastActivity);
        if (calmMs >= 2000u && idle >= calmMs - 2000u && !calmSoundPlayed) {
            calmSoundPlayed = true;
            if (allowed && idle < calmMs) { since = now; interval = 0; return choose(random); }
        }
        if (uint32_t(now - since) < interval) return -1;
        since = now; interval = 0;
        if (!allowed || idle < 30000u || (calmMs && idle >= calmMs)) return -1;
        return choose(random);
    }
};
}
