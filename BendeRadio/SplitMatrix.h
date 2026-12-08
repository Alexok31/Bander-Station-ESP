#pragma once

#include <Arduino.h>
#include <GyverGFX.h>
#include <cstring>

// One logical 40x8 face: mouth x=0..23, eyes x=24..39. Preserve the
// GyverMAX7219 default pixel orientation and row-interleaved buffer layout.
// GPIO work starts only in begin(), never in a global constructor.
template<uint8_t MouthCount, uint8_t EyeCount, uint8_t MouthCs, uint8_t EyeCs,
         uint8_t DataPin, uint8_t ClockPin>
class SplitMatrix : public GyverGFX {
public:
    static constexpr uint8_t modules = MouthCount + EyeCount;
    static_assert(MouthCount > 0 && EyeCount > 0, "Both display chains are required");
    static_assert(MouthCs != EyeCs, "Display chains need independent CS pins");

    SplitMatrix() : GyverGFX(modules * 8, 8) {}

    void begin() {
        // Both LOAD pins must be idle before any shared clock transitions.
        digitalWrite(MouthCs, HIGH);
        digitalWrite(EyeCs, HIGH);
        pinMode(MouthCs, OUTPUT);
        pinMode(EyeCs, OUTPUT);
        pinMode(DataPin, OUTPUT);
        pinMode(ClockPin, OUTPUT);
        digitalWrite(ClockPin, LOW);
        writeRegisterAll(0x0c, 0); // Blank until configuration and RAM are ready.
        writeRegisterAll(0x0f, 0);
        writeRegisterAll(0x09, 0);
        writeRegisterAll(0x0b, 7);
        setBright(0);
        clearDisplay();
        writeRegisterAll(0x0c, 1);
    }

    void dot(int x, int y, uint8_t value = GFX_FILL) override {
        if (x < 0 || x >= modules * 8 || y < 0 || y >= 8) return;
        auto& b = buffer[y * modules + modules - 1 - x / 8];
        const uint8_t mask = uint8_t(1u << (x & 7));
        if (value) b |= mask;
        else b &= uint8_t(~mask);
    }

    bool get(int16_t x, int16_t y) const {
        if (x < 0 || x >= modules * 8 || y < 0 || y >= 8) return false;
        return buffer[y * modules + modules - 1 - x / 8] & (1u << (x & 7));
    }

    void clear() override { memset(buffer, 0, sizeof(buffer)); }

    void update() override { sendFrame(false); }
    void clearDisplay() { sendFrame(true); } // Keep the animation buffer intact.

    void setBright(int value) { writeRegisterAll(0x0a, uint8_t(value) & 15); }
    void setBright(const uint8_t* values) {
        writeValues(MouthCs, MouthCount, 0, 0x0a, values);
        writeValues(EyeCs, EyeCount, MouthCount, 0x0a, values);
    }

    void writeRegisterAll(uint8_t reg, uint8_t value) {
        writeChain(MouthCs, MouthCount, reg, value);
        writeChain(EyeCs, EyeCount, reg, value);
    }

    uint8_t buffer[modules * 8] = {};

private:
    void start(uint8_t cs) {
        digitalWrite(ClockPin, LOW);
        digitalWrite(cs, LOW);
    }
    void send(uint8_t reg, uint8_t value) {
        shiftOut(DataPin, ClockPin, MSBFIRST, reg);
        shiftOut(DataPin, ClockPin, MSBFIRST, value);
    }
    void writeChain(uint8_t cs, uint8_t count, uint8_t reg, uint8_t value) {
        start(cs);
        for (uint8_t i = 0; i < count; ++i) send(reg, value);
        digitalWrite(cs, HIGH);
    }
    void writeValues(uint8_t cs, uint8_t count, uint8_t first,
                     uint8_t reg, const uint8_t* values) {
        start(cs);
        for (uint8_t i = count; i > 0; --i) send(reg, values[first + i - 1] & 15);
        digitalWrite(cs, HIGH);
    }
    void sendFrame(bool blank) {
        for (uint8_t row = 0; row < 8; ++row) {
            // Original wire order per row: eye1, eye0, mouth2, mouth1, mouth0.
            start(MouthCs);
            for (uint8_t i = 0; i < MouthCount; ++i)
                send(8 - row, blank ? 0 : buffer[row * modules + EyeCount + i]);
            digitalWrite(MouthCs, HIGH);
            start(EyeCs);
            for (uint8_t i = 0; i < EyeCount; ++i)
                send(8 - row, blank ? 0 : buffer[row * modules + i]);
            digitalWrite(EyeCs, HIGH);
        }
    }
};
