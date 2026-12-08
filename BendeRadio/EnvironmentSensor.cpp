#include "EnvironmentSensor.h"
#include <Arduino.h>
#include <Wire.h>
#include <math.h>
#include "RadioConfig.h"

namespace EnvironmentSensor {
namespace {
constexpr uint8_t address = 0x40;
constexpr uint32_t intervalMs = 5000, retryMs = 30000, staleMs = 60000;
enum class Kind { Unknown, ShtCompatible, Hdc1080 };
enum class Phase { Probe, Start, Temperature, Humidity, Combined };
Kind kind = Kind::Unknown;
Phase phase = Phase::Probe;
uint32_t due = 0;
float pendingTemperature = 0;
Reading cached;
portMUX_TYPE mux = portMUX_INITIALIZER_UNLOCKED;
size_t lastReadCount = 0;

uint8_t crc(const uint8_t* data, size_t n) {
    uint8_t result = 0;
    while (n--) {
        result ^= *data++;
        for (uint8_t bit = 0; bit < 8; ++bit)
            result = result & 0x80 ? (result << 1) ^ 0x31 : result << 1;
    }
    return result;
}
bool write(const uint8_t* data, size_t n, bool stop = true) {
    Wire.beginTransmission(address);
    Wire.write(data, n);
    const uint8_t error = Wire.endTransmission(stop);
    portENTER_CRITICAL(&mux);
    cached.lastI2cError = error;
    portEXIT_CRITICAL(&mux);
    return error == 0;
}
bool command(uint8_t value) { return write(&value, 1); }
bool read(uint8_t* data, size_t n) {
    lastReadCount = Wire.requestFrom(address, n);
    for (size_t i = 0; i < lastReadCount && i < n; ++i) data[i] = Wire.read();
    return lastReadCount == n;
}
bool reg16(uint8_t reg, uint16_t& value) {
    uint8_t data[2];
    if (!write(&reg, 1)) return false;
    delay(1); // ID registers only; allow compatible modules to latch the pointer.
    if (!read(data, 2)) return false;
    value = (uint16_t(data[0]) << 8) | data[1];
    return true;
}
void fail(const char* reason) {
    portENTER_CRITICAL(&mux);
    cached.available = false;
    cached.status = reason;
    ++cached.errors;
    portEXIT_CRITICAL(&mux);
    kind = Kind::Unknown;
    phase = Phase::Probe;
    due = millis() + retryMs;
}
bool identify() {
    Wire.beginTransmission(address);
    if (Wire.endTransmission() != 0) { fail("no_ack_0x40"); return false; }
    const char* model = "SHT2x/HTU21D-compatible";
    uint16_t id = 0, manufacturer = 0;
    const uint8_t cmd[] = {0xFC, 0xC9};
    uint8_t serial[6] = {};
    const bool sent = write(cmd, sizeof(cmd));
    const bool received = sent && read(serial, sizeof(serial));
    char probe[96] = {};
    snprintf(probe, sizeof(probe), "tx=%u rx=%u n=%u FC:C9=%02X%02X%02X%02X%02X%02X crc=%02X/%02X",
             sent, received, unsigned(lastReadCount), serial[0], serial[1], serial[2], serial[3], serial[4], serial[5],
             crc(serial, 2), crc(serial + 3, 2));
    portENTER_CRITICAL(&mux);
    memcpy(cached.probe, probe, sizeof(probe));
    portEXIT_CRITICAL(&mux);
    if (received) {
        if (crc(serial, 2) != serial[2] || crc(serial + 3, 2) != serial[5]) {
            fail("unrecognized_id_or_crc"); return false;
        }
        const uint8_t idCommand[] = {0xFA, 0x0F};
        uint8_t serialA[8];
        if (!write(idCommand, sizeof(idCommand)) || !read(serialA, sizeof(serialA))) {
            fail("serial_read_failed"); return false;
        }
        bool nonzero = serial[0] || serial[1] || serial[3] || serial[4];
        for (size_t i = 0; i < sizeof(serialA); i += 2) {
            if (crc(serialA + i, 1) != serialA[i + 1]) {
                fail("serial_crc_failed"); return false;
            }
            nonzero |= serialA[i] != 0;
        }
        if (!nonzero) { fail("empty_serial_id"); return false; }
        id = serial[0];
        if (id == 0x15) model = "Si7021";
        else if (id == 0x14) model = "Si7020";
        else if (id == 0x0D) model = "Si7013";
        kind = Kind::ShtCompatible;
    } else if (reg16(0xFF, id) && id == 0x1050 &&
               reg16(0xFE, manufacturer) && manufacturer == 0x5449) {
        // 0xFE is a reset command on Si70xx/SHT2x: only read after HDC device ID.
        kind = Kind::Hdc1080;
        model = "HDC1080";
        const uint8_t config[] = {0x02, 0x10, 0x00}; // T+RH, 14-bit, heater off.
        if (!write(config, sizeof(config))) { fail("configuration_failed"); return false; }
    } else {
        // Compatible modules may omit ID commands. Only CRC/type-checked T AND
        // RH measurements can make data available; do not claim an exact model.
        id = 0;
        kind = Kind::ShtCompatible;
    }
    if (kind == Kind::ShtCompatible) {
        const uint8_t userReg = 0xE7;
        uint8_t value;
        if (!write(&userReg, 1) || !read(&value, 1) || value == 0xFF) {
            fail("configuration_read_failed"); return false;
        }
        const uint8_t config[] = {0xE6, uint8_t(value & ~0x85)};
        if (!write(config, sizeof(config))) { fail("configuration_failed"); return false; }
    }
    portENTER_CRITICAL(&mux);
    cached.model = model;
    cached.deviceId = id;
    cached.status = "measuring";
    portEXIT_CRITICAL(&mux);
    Serial.printf("[Environment] %s addr=0x40 id=0x%04X\n", model, id);
    return true;
}
void publish(float temperature, float humidity) {
    if (!isfinite(temperature) || !isfinite(humidity) || temperature < -40 || temperature > 125 ||
        humidity < -6 || humidity > 119) { fail("out_of_range"); return; }
    portENTER_CRITICAL(&mux);
    cached.temperatureC = temperature;
    cached.humidityPct = constrain(humidity, 0.0f, 100.0f);
    cached.sampledMs = millis();
    cached.available = true;
    cached.status = "ok";
    ++cached.samples;
    portEXIT_CRITICAL(&mux);
    phase = Phase::Start;
    due = millis() + intervalMs;
}
bool measurement(uint16_t& value, bool humidity) {
    uint8_t data[3];
    if (!read(data, sizeof(data))) { fail("measurement_read_failed"); return false; }
    if (crc(data, 2) != data[2]) { fail("measurement_crc_failed"); return false; }
    if (bool(data[1] & 2) != humidity) { fail("measurement_type_failed"); return false; }
    value = ((uint16_t(data[0]) << 8) | data[1]) & 0xFFFC;
    return true;
}
}

void init() {
    // MPU normally initializes the shared bus before us, including when absent.
    if (!RadioConfig::mpu6050Enable)
        Wire.begin(RadioConfig::mpu6050SdaPin, RadioConfig::mpu6050SclPin);
    Wire.setTimeOut(10);
    Wire.setClock(100000); // Both sensors support standard mode; more margin on the assembled harness.
    phase = Phase::Probe;
    due = millis() + 20;
}
void poll() {
    if (int32_t(millis() - due) < 0) return;
    switch (phase) {
    case Phase::Probe:
        if (identify()) { phase = Phase::Start; due = millis(); }
        break;
    case Phase::Start:
        if (!command(kind == Kind::Hdc1080 ? 0x00 : 0xF3)) { fail("start_failed"); break; }
        // SHT2x no-hold erratum: no more SCL edges during the critical 15–18.5 us window.
        delayMicroseconds(25);
        phase = kind == Kind::Hdc1080 ? Phase::Combined : Phase::Temperature;
        due = millis() + (kind == Kind::Hdc1080 ? 20 : 100);
        break;
    case Phase::Temperature: {
        uint16_t raw;
        if (!measurement(raw, false)) break;
        pendingTemperature = 175.72f * raw / 65536.0f - 46.85f;
        if (!command(0xF5)) { fail("humidity_start_failed"); break; }
        delayMicroseconds(25);
        phase = Phase::Humidity;
        due = millis() + 40;
        break;
    }
    case Phase::Humidity: {
        uint16_t raw;
        if (measurement(raw, true)) publish(pendingTemperature, 125.0f * raw / 65536.0f - 6.0f);
        break;
    }
    case Phase::Combined: {
        uint8_t data[4];
        if (!read(data, 4)) { fail("measurement_read_failed"); break; }
        const uint16_t t = (uint16_t(data[0]) << 8) | data[1];
        const uint16_t h = (uint16_t(data[2]) << 8) | data[3];
        publish(165.0f * t / 65536.0f - 40.0f, 100.0f * h / 65536.0f);
        break;
    }
    }
}
Reading reading() {
    portENTER_CRITICAL(&mux);
    Reading result = cached;
    portEXIT_CRITICAL(&mux);
    result.ageMs = uint32_t(millis() - result.sampledMs);
    if (result.available && result.ageMs > staleMs) {
        result.available = false;
        result.status = "stale";
    }
    return result;
}
}
