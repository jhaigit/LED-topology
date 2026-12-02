// EEPROM for the host build of the sketch: an array that starts erased. The
// harness loads it from a file and writes it back, so a test can restart the
// "board" and find its settings.

#ifndef STREAM_HOST_EEPROM_H
#define STREAM_HOST_EEPROM_H

#include <cstdint>
#include <cstring>

struct EEPROMClass {
    uint8_t data[1080];  // the Teensy 4.0's emulated EEPROM
    EEPROMClass() { std::memset(data, 0xFF, sizeof(data)); }
    template <class T> T& get(int address, T& value) {
        std::memcpy(&value, data + address, sizeof(T));
        return value;
    }
    template <class T> const T& put(int address, const T& value) {
        std::memcpy(data + address, &value, sizeof(T));
        return value;
    }
};

static EEPROMClass EEPROM;

#endif // STREAM_HOST_EEPROM_H
