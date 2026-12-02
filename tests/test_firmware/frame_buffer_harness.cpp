// Host-side harness for the frame buffer of ltp_stream_serial
// (arduino/ltp_stream_serial/frame_buffer.h) and the engine's fxWireIndex().
//
// Usage: frame_buffer_harness numPixels width layout op...
// The ops are carried out in order on one buffer:
//   pattern:E:T        fxBeginFrame for effect E at fxTime T, then
//                      fbRenderPattern(numPixels)
//   begin              fbHostBegin()
//   fill:S:E:R:G:B     fbFill(S, E, R, G, B)
//   write:S:C          fbWrite(S, C, data), where pixel k of data is hostPixel(S + k)
//
// Output, raw bytes: the whole buffer (FRAME_BUFFER_PIXELS triplets, by wire
// position), then fbRead() of every logical pixel (numPixels triplets), then
// fxWireIndex() of every logical pixel (numPixels little-endian words), then
// one byte: fbHostOwned.

#include <cstdio>
#include <cstdlib>
#include <cstdint>
#include <cstring>
#include <vector>

#include "ltp_fx.h"

#ifndef FRAME_BUFFER_PIXELS
#define FRAME_BUFFER_PIXELS 256
#endif
#include "frame_buffer.h"

// What the "host" sends for logical pixel i: different for every pixel a test uses.
static void hostPixel(uint32_t i, uint8_t rgb[3]) {
    rgb[0] = (uint8_t)(7 * i + 1);
    rgb[1] = (uint8_t)(i >> 3);
    rgb[2] = (uint8_t)(255 - i);
}

int main(int argc, char** argv) {
    if (argc < 4) return 2;
    uint16_t numPixels = (uint16_t)std::atoi(argv[1]);
    fxSetGeometry(numPixels, (uint16_t)std::atoi(argv[2]), (uint8_t)std::atoi(argv[3]));

    for (int a = 4; a < argc; a++) {
        char op[16];
        unsigned long v[5] = {0, 0, 0, 0, 0};
        int fields = std::sscanf(argv[a], "%15[a-z]:%lu:%lu:%lu:%lu:%lu", op, &v[0], &v[1], &v[2], &v[3], &v[4]);
        if (fields < 1) return 2;
        if (!std::strcmp(op, "pattern")) {
            FxParams p;
            p.effect = (uint8_t)v[0];
            p.brightness = 255;
            p.scale = 32;
            p.palette = 0;
            p.hue = 0;
            p.saturation = 255;
            p.intensity = 128;
            p.count = 2;
            p.reverse = 0;
            fxBeginFrame(p, (uint32_t)v[1]);
            fbRenderPattern(numPixels);
        } else if (!std::strcmp(op, "begin")) {
            fbHostBegin();
        } else if (!std::strcmp(op, "fill")) {
            fbFill((uint16_t)v[0], (uint16_t)v[1], (uint8_t)v[2], (uint8_t)v[3], (uint8_t)v[4]);
        } else if (!std::strcmp(op, "write")) {
            std::vector<uint8_t> data(3 * v[1]);
            for (unsigned long k = 0; k < v[1]; k++) hostPixel((uint32_t)(v[0] + k), &data[3 * k]);
            fbWrite((uint16_t)v[0], (uint16_t)v[1], data.data());
        } else {
            return 2;
        }
    }

    std::fwrite(fbPixels, 1, sizeof(fbPixels), stdout);
    for (uint16_t i = 0; i < numPixels; i++) {
        uint8_t rgb[3];
        fbRead(i, rgb);
        std::fwrite(rgb, 1, 3, stdout);
    }
    for (uint16_t i = 0; i < numPixels; i++) {
        uint16_t w = fxWireIndex(i);
        std::fputc(w & 0xFF, stdout);
        std::fputc(w >> 8, stdout);
    }
    std::fputc(fbHostOwned ? 1 : 0, stdout);
    return 0;
}
