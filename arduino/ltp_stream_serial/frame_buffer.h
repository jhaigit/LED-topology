/**
 * LTP Stream (serial) - the frame buffer of the frame_buffer control
 *
 * With frame_buffer on, the firmware works the way LED firmware usually
 * does: a frame is kept in RAM and sent from there. The buffer is filled
 * either by the pattern engine - the frame it would otherwise have sent
 * pixel by pixel - or by pixel data from the host.
 *
 * Nothing here touches hardware, so the tests compile it for the host
 * (tests/test_firmware/test_frame_buffer.py). Sending the buffer is
 * ws2812_buffer_teensy4.h.
 *
 * Needs FRAME_BUFFER_PIXELS and, before it, <ltp_fx.h>.
 */

#ifndef LTP_STREAM_FRAME_BUFFER_H
#define LTP_STREAM_FRAME_BUFFER_H

#include <stdint.h>
#include <string.h>

// One RGB triplet per LED, in the order the LEDs are wired: fbPixels[0] is
// the first LED of the chain. Brightness and the colour order of the wire
// are applied when the frame is sent, not here.
static uint8_t fbPixels[FRAME_BUFFER_PIXELS][3];

// Who filled the buffer. False: the pattern engine, which draws a new frame
// whenever one is due. True: the host, whose pixels stay until it changes
// them, and are shown when it says so.
static bool fbHostOwned;

static void fbClear() {
    memset(fbPixels, 0, sizeof(fbPixels));
}

// Draw the pattern engine's current frame (fxBeginFrame() has been called)
// into the first `count` LEDs.
static void fbRenderPattern(uint16_t count) {
    fxStart();
    for (uint16_t i = 0; i < count; i++) fxNext(fbPixels[i]);
}

// The host is about to write pixels. The first time, a pattern frame is still
// in the buffer: clear it, so that a command which sets only some pixels
// leaves the rest dark, not showing a piece of the pattern.
static void fbHostBegin() {
    if (fbHostOwned) return;
    fbClear();
    fbHostOwned = true;
}

// Pixels are addressed by the host in logical order: row by row from the top
// left of a matrix (column by column if it is wired in columns), as the
// matrix_layout control and pixel read-back have it. fxWireIndex() turns
// that into a place in the chain. The callers have checked the range.

// Logical pixels start..end-1 to one colour.
static void fbFill(uint16_t start, uint16_t end, uint8_t r, uint8_t g, uint8_t b) {
    for (uint16_t i = start; i < end; i++) {
        uint8_t* p = fbPixels[fxWireIndex(i)];
        p[0] = r;
        p[1] = g;
        p[2] = b;
    }
}

// `count` logical pixels from `start`, from RGB triplets.
static void fbWrite(uint16_t start, uint16_t count, const uint8_t* rgb) {
    for (uint16_t i = 0; i < count; i++) {
        memcpy(fbPixels[fxWireIndex(start + i)], rgb + 3 * (uint32_t)i, 3);
    }
}

// One logical pixel, as stored.
static void fbRead(uint16_t index, uint8_t rgb[3]) {
    memcpy(rgb, fbPixels[fxWireIndex(index)], 3);
}

#endif // LTP_STREAM_FRAME_BUFFER_H
