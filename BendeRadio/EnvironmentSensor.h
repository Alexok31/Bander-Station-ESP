#pragma once
#include <stdint.h>

namespace EnvironmentSensor {
struct Reading {
    bool available = false;
    float temperatureC = 0, humidityPct = 0;
    uint32_t sampledMs = 0, ageMs = 0, samples = 0, errors = 0;
    uint16_t deviceId = 0;
    char probe[96] = {};
    uint8_t lastI2cError = 0;
    char rawIds[160] = {};
    const char* model = "unknown";
    const char* status = "not_initialized";
};
// Owns no task: init/poll run on the same UI core as MPU-6050.
void init();
void poll();
Reading reading(); // Thread-safe cached data; never touches I2C.
}
