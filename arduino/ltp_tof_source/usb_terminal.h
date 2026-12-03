/**
 * LTP ToF Source - USB terminal
 *
 * Line-based commands over USB serial: WiFi and name set-up, every control by
 * name, and a look at what the sensor sees without any network. The commands
 * themselves are in the sketch, beside the state they touch.
 */

#ifndef USB_TERMINAL_H
#define USB_TERMINAL_H

#include <Arduino.h>
#include "config.h"

class UsbTerminal {
public:
    void begin() {
        linePos = 0;
        Serial.println();
        Serial.println("================================");
        Serial.println("LTP ToF Source v" FIRMWARE_VERSION_TEXT);
        Serial.println("Type 'help' for commands");
        Serial.println("================================");
        Serial.println();
    }

    // Call from loop().
    void update() {
        while (Serial.available()) {
            char c = (char)Serial.read();
            if (c == '\r' || c == '\n') {
                if (linePos > 0) {
                    lineBuffer[linePos] = '\0';
                    linePos = 0;
                    processCommand(lineBuffer);
                }
            } else if (c == '\b' || c == 127) {
                if (linePos > 0) {
                    linePos--;
                    Serial.print("\b \b");
                }
            } else if (linePos < TERMINAL_LINE_MAX - 1) {
                lineBuffer[linePos++] = c;
                Serial.print(c);    // echo
            }
        }
    }

    void processCommand(const char* line);

private:
    char lineBuffer[TERMINAL_LINE_MAX];
    uint8_t linePos = 0;

    void cmdHelp();
    void cmdInfo();
    void cmdZones();
    void cmdControls();
    void cmdGet(const char* args);
    void cmdSet(const char* args);
    void cmdWifi(const char* args);
    void cmdName(const char* args);
};

#endif // USB_TERMINAL_H
