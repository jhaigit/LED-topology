/**
 * LTP ToF Source - the data packet
 *
 * One frame in one UDP datagram, as libltp's DataPacket reads it
 * (src/libltp/protocol.py, spec/protocol.md section 3.3). All multi-byte
 * fields are big-endian.
 *
 *   0-1   magic 0x4C54 ("LT")
 *   2     version (high four bits) and flags (low four): both 0
 *   3     chunk index: 0, the frame is never split
 *   4-7   sequence number
 *   8     colour format: 0x01, RGB
 *   9     encoding: 0x00, raw
 *   10-11 pixel count
 *   12-   pixels, three bytes each: red, green, blue
 *
 * Touches no hardware: the tests build it for the host.
 */

#ifndef LTP_PACKET_H
#define LTP_PACKET_H

#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define LTP_PACKET_MAGIC        0x4C54
#define LTP_PACKET_HEADER_SIZE  8
#define LTP_FRAME_HEADER_SIZE   4
#define LTP_COLOR_RGB           0x01
#define LTP_ENCODING_RAW        0x00
#define LTP_BYTES_PER_RGB_PIXEL 3

#define LTP_RGB_PACKET_SIZE(pixels) \
    (LTP_PACKET_HEADER_SIZE + LTP_FRAME_HEADER_SIZE + (pixels) * LTP_BYTES_PER_RGB_PIXEL)

// Build a packet of `pixelCount` RGB pixels. Returns its length, or 0 if
// `out` is too small.
static inline size_t ltpBuildRgbPacket(uint8_t* out, size_t outSize, uint32_t sequence,
                                       const uint8_t* rgb, uint16_t pixelCount) {
    size_t length = LTP_RGB_PACKET_SIZE((size_t)pixelCount);
    if (outSize < length) return 0;
    out[0] = (uint8_t)(LTP_PACKET_MAGIC >> 8);
    out[1] = (uint8_t)(LTP_PACKET_MAGIC & 0xFF);
    out[2] = 0;
    out[3] = 0;
    out[4] = (uint8_t)(sequence >> 24);
    out[5] = (uint8_t)(sequence >> 16);
    out[6] = (uint8_t)(sequence >> 8);
    out[7] = (uint8_t)sequence;
    out[8] = LTP_COLOR_RGB;
    out[9] = LTP_ENCODING_RAW;
    out[10] = (uint8_t)(pixelCount >> 8);
    out[11] = (uint8_t)(pixelCount & 0xFF);
    memcpy(out + LTP_PACKET_HEADER_SIZE + LTP_FRAME_HEADER_SIZE, rgb,
           (size_t)pixelCount * LTP_BYTES_PER_RGB_PIXEL);
    return length;
}

#endif // LTP_PACKET_H
