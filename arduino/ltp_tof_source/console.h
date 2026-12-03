/**
 * LTP ToF Source - console output
 *
 * Everything the firmware prints goes through `console`. It writes to the
 * USB serial port only when the port has room: with nothing plugged into
 * USB, a plain Serial.print() would hold the loop up, and the frames with it.
 */

#ifndef CONSOLE_H
#define CONSOLE_H

#include <Arduino.h>

class ConsolePrint : public Print {
public:
    size_t write(uint8_t c) override {
        if (Serial.availableForWrite() > 0) Serial.write(c);
        return 1;
    }

    size_t write(const uint8_t* buffer, size_t size) override {
        if (Serial.availableForWrite() > 0) Serial.write(buffer, size);
        return size;
    }
};

// Defined in the sketch.
extern ConsolePrint console;

#endif // CONSOLE_H
