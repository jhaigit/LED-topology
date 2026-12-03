/**
 * LTP Stream (serial) - WS2812 output from a frame buffer, Teensy 4.x
 *
 * The ordinary way to drive WS2812 from this processor, used while the
 * frame_buffer control is on: PJRC's WS2812Serial library, as it comes with
 * the Teensy core, unmodified. It keeps the whole frame in RAM - 3 bytes per
 * LED as drawn and 12 more as the UART characters to send - and hands the
 * characters to the UART by DMA.
 *
 * It uses the UART, the pin, the baud rate and the character encoding of the
 * stream driver in ws2812_teensy4.h, which took them from it. Both therefore
 * put the same waveform on the wire and differ only in where the characters
 * come from: here a buffer and DMA, there a ring filled as the pixels are
 * calculated and emptied by an interrupt. That makes this the reference for
 * the stream driver, which had never run on a board when this was written:
 * a panel that shows the pattern with frame_buffer on and not with it off
 * has a fault in the stream driver, not in the circuit.
 *
 * The two cannot share the UART at one time. bufTakeUart() and wsInit() each
 * set it up from scratch for their own use; platform_teensy.h calls the one
 * for the mode being entered.
 */

#ifndef LTP_STREAM_WS2812_BUFFER_TEENSY4_H
#define LTP_STREAM_WS2812_BUFFER_TEENSY4_H

#include <Arduino.h>
#include <WS2812Serial.h>

// The library's size is fixed when it is built, like any frame buffer's: it
// always sends FRAME_BUFFER_PIXELS LEDs. Fewer are padded with black; more
// cannot be driven in this mode (ltp_fx_controls.h refuses the settings).
static uint8_t bufDrawing[FRAME_BUFFER_PIXELS * 3];
static DMAMEM uint8_t bufDisplay[FRAME_BUFFER_PIXELS * WS_CHARS_PER_PIXEL];

// The order of the colour bytes on the wire is a control here, so the
// library is told RGB - send the three bytes as given - and given them in
// wire order.
static WS2812Serial bufLeds(FRAME_BUFFER_PIXELS, bufDisplay, bufDrawing, WS2812_PIN_NUMBER, WS2812_RGB);

// How long a frame is on the wire.
#define BUF_FRAME_US  ((uint32_t)FRAME_BUFFER_PIXELS * WS_PIXEL_US)

static uint32_t bufStartedUs;  // micros() when the last frame began to go out
static bool bufSent;           // a frame has been sent since the UART was taken

// Give the UART to the library. The first call also has it claim its DMA
// channel; later calls reuse that one.
static bool bufTakeUart() {
    // Let a streamed frame latch first, or the LEDs take the first buffered
    // frame for more of it.
    while ((uint32_t)(micros() - wsFrameEndUs) < LED_LATCH_US) {}
    bufSent = false;
    return bufLeds.begin();
}

// Wait until the library has finished with the UART, before wsInit() takes
// it back. The library has no call that says so on this processor: go by the
// time a frame takes, then by the UART's own "transmission complete".
static void bufReleaseUart() {
    if (bufSent) {
        while ((uint32_t)(micros() - bufStartedUs) < BUF_FRAME_US) {}
        uint32_t waitFrom = micros();
        while (!(WS_UART.STAT & LPUART_STAT_TC) && (uint32_t)(micros() - waitFrom) < WS_STALL_US) {}
    }
    wsFrameEndUs = micros();
}

// Send a frame: `count` RGB triplets in wire order, then black up to the size
// of the buffer. Returns as soon as the frame is on its way; if the one
// before is still going out, the library waits for it and for the latch time.
static void bufShow(const uint8_t (*frame)[3], uint16_t count, uint8_t brightness, const uint8_t order[3]) {
    for (uint16_t i = 0; i < FRAME_BUFFER_PIXELS; i++) {
        if (i < count) {
            bufLeds.setPixel(i, frame[i][order[0]], frame[i][order[1]], frame[i][order[2]]);
        } else {
            bufLeds.setPixel(i, 0, 0, 0);
        }
    }
    bufLeds.setBrightness(brightness);
    bufLeds.show();
    bufStartedUs = micros();
    bufSent = true;
}

#endif // LTP_STREAM_WS2812_BUFFER_TEENSY4_H
