// A stand-in for the board, for running the ltp_stream_serial sketch on the
// host: everything the sketch asks of platform_teensy.h, with the LED output
// replaced by a record of what would have been sent. The sketch includes this
// instead of its own platform header when STREAM_HOST_PLATFORM is defined.
//
// Records go to stdout, each a type byte and then:
//   'S'  a frame from the stream driver: led type, count (2), total (2),
//        the 3 colour-order indices, then `count` RGB triplets in wire
//        order, as the pattern engine gave them
//   'B'  a frame from the frame buffer: count (2), brightness, the 3
//        colour-order indices, then `count` RGB triplets in wire order
//   'U'  the WS2812 pin changed hands: 1 to the buffer driver, 0 to the stream
//   'X'  the board restarted
// ('H', bytes the sketch sent to the host, and 'L', bytes it sent to the
// status display, are written by the harness.)

#ifndef STREAM_HOST_PLATFORM_H
#define STREAM_HOST_PLATFORM_H

#include <cstdio>
#include <cstdlib>
#include <vector>

static Stream hostStream;
#define HOST hostStream

#if HAS_STATUS_LCD
// The status display's UART as the sketch sees it: the transmit buffer of the
// Teensy core's Serial1, which the harness empties at the display's pace. On
// the board a write to a full buffer waits for room. The sketch must never
// make one, so here it ends the run.
struct HostLcdPort {
    // The core's buffer is 64 bytes (SERIAL1_TX_BUFFER_SIZE), and one of
    // them is never used: availableForWrite() says 63 when it is empty.
    static constexpr int CAPACITY = 63;
    int queued = 0;                // in the buffer, not yet on the wire
    std::vector<uint8_t> sent;     // written since the harness last took them

    void begin(long) {}
    int availableForWrite() { return CAPACITY - queued; }
    size_t write(uint8_t b) {
        if (queued >= CAPACITY) {
            std::fputs("the sketch wrote to a full display UART: on the board it would have waited\n", stderr);
            std::exit(4);
        }
        queued++;
        sent.push_back(b);
        return 1;
    }
};
static HostLcdPort hostLcd;
#define STATUS_LCD_PORT hostLcd
#endif

// Set by the harness: the `load` a stream frame reports, and how many of the
// next stream frames go wrong, which the sketch counts as cut short.
static uint8_t hostLoad;
static int hostFramesToCut;

static void recordByte(uint8_t b) { std::fputc(b, stdout); }
static void recordWord(uint16_t w) {
    recordByte((uint8_t)(w & 0xFF));
    recordByte((uint8_t)(w >> 8));
}

// Set by the harness: called when the sketch asks for a restart.
static void (*hostOnReboot)();

static void platformInit() {}

static uint16_t platformElapsedMs() {
    static uint32_t last;
    uint32_t now = millis();
    uint16_t ms = (uint16_t)(now - last);
    last = now;
    return ms;
}

static bool platformShow(uint8_t ledType, uint16_t count, uint16_t total, const uint8_t order[3]) {
    recordByte('S');
    recordByte(ledType);
    recordWord(count);
    recordWord(total);
    for (int k = 0; k < 3; k++) recordByte(order[k]);
    for (uint16_t i = 0; i < count; i++) {
        uint8_t rgb[3];
        fxNext(rgb);
        std::fwrite(rgb, 1, 3, stdout);
    }
#if HAS_LOAD_CONTROL
    fxRuntime.load = hostLoad;
#endif
    if (hostFramesToCut > 0) {
        hostFramesToCut--;
        return false;
    }
    return true;
}

#if HAS_FRAME_BUFFER
static void platformUseBuffer() {
    recordByte('U');
    recordByte(1);
}

static void platformUseStream() {
    recordByte('U');
    recordByte(0);
}

static void platformShowBuffer(const uint8_t (*frame)[3], uint16_t count, uint8_t brightness,
                               const uint8_t order[3]) {
    recordByte('B');
    recordWord(count);
    recordByte(brightness);
    for (int k = 0; k < 3; k++) recordByte(order[k]);
    std::fwrite(frame, 3, count, stdout);
}
#endif

static void platformPatternChanged() {}
static bool platformHostOverflow() { return false; }
static void platformHostDiscard() {}

static void platformReboot() {
    recordByte('X');
    if (hostOnReboot) hostOnReboot();
    std::exit(0);
}

static uint8_t platformLedTypeCode(uint8_t ledType) {
    switch (ledType) {
        case FXLED_APA102:  return LED_TYPE_APA102;
        case FXLED_LPD8806: return LED_TYPE_LPD8806;
        default:            return LED_TYPE_WS2812;
    }
}

static uint8_t platformDataPin(uint8_t ledType) {
    return ledType == FXLED_WS2812 ? WS2812_PIN_NUMBER : APA102_DATA_PIN_NUMBER;
}

static uint8_t platformClockPin(uint8_t ledType) {
    return ledType == FXLED_WS2812 ? 0 : APA102_CLOCK_PIN_NUMBER;
}

#endif // STREAM_HOST_PLATFORM_H
