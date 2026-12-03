// Stand-in for the Arduino core, for building ltp_tof_source on the host.
// Only what the sketch uses. Pin numbers are those of the XIAO ESP32-C6
// variant, so that the logged pin activity reads like the real board's.

#ifndef TOF_HOST_ARDUINO_H
#define TOF_HOST_ARDUINO_H

#include <math.h>
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "host_api.h"

typedef uint8_t byte;

#define LOW             0
#define HIGH            1
#define INPUT           0
#define OUTPUT          1
#define INPUT_PULLUP    2
#define FALLING         2
#define IRAM_ATTR

static const uint8_t D0 = 0, D1 = 1, D2 = 2, D3 = 21, D4 = 22, D5 = 23, D6 = 16;
static const uint8_t SDA = 22, SCL = 23;
static const uint8_t LED_BUILTIN = 15;
static const uint8_t WIFI_ANT_CONFIG = 14;

inline uint32_t millis() { return hostMillis(); }
inline void delay(uint32_t ms) { hostDelay(ms); }
inline void pinMode(int pin, int mode) { hostPinMode(pin, mode); }
inline void digitalWrite(int pin, int level) { hostPinWrite(pin, level); }
inline int digitalPinToInterrupt(int pin) { return pin; }
inline void attachInterrupt(int pin, void (*isr)(), int) { hostAttachInterrupt(pin, isr); }

class Print {
public:
    virtual ~Print() {}
    virtual size_t write(uint8_t c) = 0;
    virtual size_t write(const uint8_t* buffer, size_t size) {
        for (size_t i = 0; i < size; i++) write(buffer[i]);
        return size;
    }
    size_t print(const char* text) { return write((const uint8_t*)text, strlen(text)); }
    size_t print(char c) { return write((uint8_t)c); }
    size_t println() { return print("\r\n"); }
    size_t println(const char* text) { return print(text) + println(); }
    size_t printf(const char* format, ...) __attribute__((format(printf, 2, 3))) {
        char text[512];
        va_list args;
        va_start(args, format);
        int length = vsnprintf(text, sizeof(text), format, args);
        va_end(args);
        if (length < 0) return 0;
        if ((size_t)length >= sizeof(text)) length = sizeof(text) - 1;
        return write((const uint8_t*)text, (size_t)length);
    }
};

// The USB serial port: stdin and stdout of the harness.
class HostSerial : public Print {
public:
    void begin(unsigned long) {}
    int available() { return hostSerialAvailable(); }
    int read() { return hostSerialRead(); }
    int availableForWrite() { return 256; }
    size_t write(uint8_t c) override { hostSerialWrite(&c, 1); return 1; }
    size_t write(const uint8_t* buffer, size_t size) override { hostSerialWrite(buffer, size); return size; }
    using Print::print;
};
extern HostSerial Serial;

class EspClass {
public:
    void restart() { hostRestart(); }
    uint32_t getFreeHeap() { return 0; }
};
extern EspClass ESP;

class IPAddress {
public:
    IPAddress() : bytes{0, 0, 0, 0} {}
    IPAddress(uint8_t a, uint8_t b, uint8_t c, uint8_t d) : bytes{a, b, c, d} {}
    uint8_t operator[](int i) const { return bytes[i]; }
private:
    uint8_t bytes[4];
};

#endif
