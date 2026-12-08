#pragma once

#include <Arduino.h>

// Stack-only timing: no task, allocation, network traffic or steady-state logs.
// Reports AFTER an operation returns; this is diagnostic, not a watchdog/reset.
class LoopTrace {
public:
    LoopTrace(const char* lane, const char* stage)
        : lane_(lane), stage_(stage), since_(millis()) {}
    ~LoopTrace() { step(nullptr); }
    void step(const char* next) {
        const uint32_t elapsed = uint32_t(millis() - since_);
        if (stage_ && elapsed >= 250u) {
            Serial.printf("[Stall] %s/%s blocked=%lums heap=%u\n", lane_, stage_,
                          (unsigned long)elapsed, (unsigned)ESP.getFreeHeap());
        }
        stage_ = next;
        since_ = millis();
    }
    LoopTrace(const LoopTrace&) = delete;
    LoopTrace& operator=(const LoopTrace&) = delete;
private:
    const char* lane_;
    const char* stage_;
    uint32_t since_;
};
