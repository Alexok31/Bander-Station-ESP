#pragma once
#include <cstdint>
#include "BenderFace.h"

namespace ChildGame {
struct Step { uint8_t clip; BenderFaceState face; uint16_t pauseMs; };
constexpr Step peek[] = {
    {0,BenderFaceState::Tired,1800},{1,BenderFaceState::Pleased,3000},
    {0,BenderFaceState::Tired,1800},{1,BenderFaceState::Pleased,3000},
    {0,BenderFaceState::Tired,1800},{1,BenderFaceState::Pleased,3000},
    {7,BenderFaceState::Pleased,1000}};
constexpr Step animals[] = {
    {2,BenderFaceState::Curious,4000},{3,BenderFaceState::Pleased,4000},
    {4,BenderFaceState::Curious,4000},{7,BenderFaceState::Pleased,1000}};
constexpr Step clap[] = {
    {5,BenderFaceState::Pleased,4000},{6,BenderFaceState::Pleased,4000},
    {6,BenderFaceState::Pleased,4000},{7,BenderFaceState::Pleased,1000}};
constexpr bool valid(uint8_t game) { return game >= 1 && game <= 3; }
constexpr Step step(uint8_t game, uint8_t index) {
    return game == 1 ? peek[index] : game == 2 ? animals[index] : clap[index];
}
constexpr uint8_t count(uint8_t game) { return game == 1 ? 7 : 4; }
// Playback completion, not estimated clip length, starts each interaction pause.
struct Sequence {
    uint8_t game = 0, index = 0;
    bool waiting = false, paused = false;
    uint32_t started = 0, ended = 0;
    constexpr void start(uint8_t value, uint32_t now) { *this = {}; game = valid(value) ? value : 0; started = now; }
    constexpr bool expired(uint32_t now) const { return game && uint32_t(now-started) >= 90000u; }
    constexpr int next(uint32_t now, bool audioBusy) {
        if (!game || expired(now)) { game = 0; return -1; }
        if (audioBusy) return -1;
        if (waiting) { waiting = false; paused = true; ended = now; return -1; }
        if (paused) {
            if (uint32_t(now-ended) < step(game,index).pauseMs) return -1;
            paused = false;
            if (++index >= count(game)) { game = 0; return -1; }
        }
        waiting = true;
        return step(game,index).clip;
    }
    constexpr BenderFaceState face() const { return game ? step(game,index).face : BenderFaceState::Idle; }
};
}
