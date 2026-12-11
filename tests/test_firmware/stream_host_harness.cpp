// The ltp_stream_serial sketch, whole, run on the host as its Teensy 4.0
// build: the real sketch, control table, pattern engine, frame buffer and
// packet parser, with stream_host/platform_host.h in place of the board.
// What it would have sent to the LEDs comes out as records, see there.
//
// Usage: stream_host_harness [eeprom-file]
//   eeprom-file   the EEPROM's contents: read at the start if it exists,
//                 written back at the end and before a restart
//
// The script is read from stdin, a sequence of:
//   'P' length(2) bytes   bytes from the host arrive; the sketch's loop runs once
//   'R' ms(2)             that many milliseconds pass, the loop running each one
//   'D' bytes(2)          the status display's UART sends this many bytes per
//                         millisecond from now on. 1 to begin with, which is
//                         9600 baud to the nearest byte; 0 is a UART that
//                         takes nothing more once its buffer is full
//   'C' frames(2)         that many of the next stream frames are cut short
//   'O' percent(2)        the load stream frames report from now on
//
// Output adds to platform_host.h's records:
//   'H' length(2) bytes   bytes the sketch sent to the host
//   'L' length(2) bytes   bytes the sketch sent to the status display
//   '.'                   end of a step: of setup(), then of each script entry
// and starts with an 'I' record of four words: where the stored settings are
// in the EEPROM, their size, and the offsets in them of the version and of
// frame_buffer.

#include <cstddef>

#include <Arduino.h>

uint32_t stubMillis = 0;
const char* GIT_COMMIT = "hosttest";
const char* BUILD_DATE = "20260101";

#include "ltp_stream_serial.ino"

static const char* eepromFile;

static void saveEeprom() {
    if (!eepromFile) return;
    FILE* f = std::fopen(eepromFile, "wb");
    if (!f) std::exit(3);
    std::fwrite(EEPROM.data, 1, sizeof(EEPROM.data), f);
    std::fclose(f);
}

static void flushHost() {
    if (hostStream.outgoing.empty()) return;
    recordByte('H');
    recordWord((uint16_t)hostStream.outgoing.size());
    std::fwrite(hostStream.outgoing.data(), 1, hostStream.outgoing.size(), stdout);
    hostStream.outgoing.clear();
}

#if HAS_STATUS_LCD
static int lcdBytesPerMs = 1;

static void flushLcd() {
    if (hostLcd.sent.empty()) return;
    recordByte('L');
    recordWord((uint16_t)hostLcd.sent.size());
    std::fwrite(hostLcd.sent.data(), 1, hostLcd.sent.size(), stdout);
    hostLcd.sent.clear();
}

// A millisecond of the display's UART putting its buffer on the wire.
static void lcdTick() {
    hostLcd.queued = hostLcd.queued > lcdBytesPerMs ? hostLcd.queued - lcdBytesPerMs : 0;
}

static void lcdSetPace(int bytesPerMs) { lcdBytesPerMs = bytesPerMs; }
#else
static void flushLcd() {}
static void lcdTick() {}
static void lcdSetPace(int) {}
#endif

static void onReboot() {
    flushHost();
    flushLcd();
    saveEeprom();
    std::fflush(stdout);
}

static int readWord() {
    int lo = std::getchar();
    int hi = std::getchar();
    if (lo == EOF || hi == EOF) std::exit(2);
    return lo | (hi << 8);
}

int main(int argc, char** argv) {
    if (argc > 1) {
        eepromFile = argv[1];
        if (FILE* f = std::fopen(eepromFile, "rb")) {
            if (std::fread(EEPROM.data, 1, sizeof(EEPROM.data), f) != sizeof(EEPROM.data)) return 3;
            std::fclose(f);
        }
    }
    hostOnReboot = onReboot;

    recordByte('I');
    recordWord(EEPROM_CONFIG_ADDR);
    recordWord((uint16_t)sizeof(FxConfig));
    recordWord((uint16_t)offsetof(FxConfig, version));
    recordWord((uint16_t)offsetof(FxConfig, frameBuffer));

    setup();
    flushHost();
    flushLcd();
    recordByte('.');

    int c;
    while ((c = std::getchar()) != EOF) {
        if (c == 'P') {
            int length = readWord();
            for (int i = 0; i < length; i++) {
                int b = std::getchar();
                if (b == EOF) return 2;
                hostStream.incoming.push_back((uint8_t)b);
            }
            loop();
            flushHost();
            flushLcd();
        } else if (c == 'R') {
            int ms = readWord();
            for (int i = 0; i < ms; i++) {
                stubMillis++;
                lcdTick();
                loop();
                flushHost();
                flushLcd();
            }
        } else if (c == 'D') {
            lcdSetPace(readWord());
        } else if (c == 'C') {
            hostFramesToCut = readWord();
        } else if (c == 'O') {
            hostLoad = (uint8_t)readWord();
        } else {
            return 2;
        }
        recordByte('.');
    }
    saveEeprom();
    return 0;
}
