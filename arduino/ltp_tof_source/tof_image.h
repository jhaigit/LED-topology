/**
 * LTP ToF Source - from a ranging frame to an 8 x 8 RGB image
 *
 * Touches no hardware: the tests build it for the host.
 *
 * The output is always 8 x 8, row by row from the top left, whatever the
 * sensor's resolution: at 4 x 4 each zone covers a 2 x 2 block of pixels. A
 * zone's distance is placed between a near and a far limit and that place is
 * looked up in a palette. Near is the bright end unless `invert` is set. A
 * zone with no valid target counts as far.
 */

#ifndef TOF_IMAGE_H
#define TOF_IMAGE_H

#include <stdint.h>

#define TOF_OUT_SIDE            8
#define TOF_OUT_PIXELS          (TOF_OUT_SIDE * TOF_OUT_SIDE)
#define TOF_MAX_ZONES           64

// The sensor's stated reach. Range limits are kept within it.
#define TOF_RANGE_LIMIT_MM      4000

// The near and far limits are never closer together than this. Without it a
// flat wall under auto range would be all noise stretched over the palette.
#define TOF_MIN_SPAN_MM         100

// Auto range: a limit jumps outward at once when the scene exceeds it and
// creeps back in by 1/2^TOF_RELAX_SHIFT of the difference per frame, so the
// colours of a scene do not pump when something passes through it. At 15
// frames a second a shift of 7 is a time constant of about 8.5 s.
#define TOF_RELAX_SHIFT         7
#define TOF_RANGE_FRACTION_BITS 8

enum : uint8_t {
    TOF_PALETTE_IRONBOW,
    TOF_PALETTE_HEAT,
    TOF_PALETTE_GRAYSCALE,
    TOF_PALETTE_ARCTIC,
    TOF_PALETTE_RAINBOW,
    TOF_PALETTE_COUNT
};

// One ranging frame as the sensor gives it: zones in the sensor's own order.
struct TofZones {
    uint8_t side;                       // zones per side: 4 or 8
    int16_t mm[TOF_MAX_ZONES];
    uint8_t valid[TOF_MAX_ZONES];       // 0 = no target the sensor trusts
};

// How a frame is to be shown.
struct TofView {
    uint8_t palette;                    // TOF_PALETTE_*
    bool invert;                        // far is the bright end
    bool autoRange;
    uint16_t rangeMinMm;                // used when autoRange is off
    uint16_t rangeMaxMm;
    uint8_t rotation;                   // quarter turns clockwise, 0-3
    bool mirror;                        // flip left to right, after rotating
    uint8_t brightness;                 // 255 = full
};

// The limits auto range has settled on, in mm << TOF_RANGE_FRACTION_BITS.
struct TofRangeTracker {
    bool primed;
    int32_t nearQ;
    int32_t farQ;
};

// The limits the last frame was drawn with, for the console.
struct TofLimits {
    int16_t nearMm;
    int16_t farMm;
};

// ----------------------------------------------------------------------------
// Orientation
// ----------------------------------------------------------------------------

// Index into the sensor's zone array of the zone shown at output pixel
// (x, y), x to the right and y down.
//
// With no rotation and no mirror the picture is the one SparkFun's example
// prints "to reflect reality": rows in the sensor's order, each row read
// backwards. Which way up that is on a given carrier depends on how the
// carrier is mounted; `rotation` and `mirror` are there to set it right.
static inline uint8_t tofZoneIndex(uint8_t x, uint8_t y, uint8_t side,
                                   uint8_t rotation, bool mirror) {
    const uint8_t last = TOF_OUT_SIDE - 1;
    if (mirror) x = last - x;

    // Where this pixel was before the picture was turned clockwise.
    uint8_t sx, sy;
    switch (rotation & 3) {
        default: sx = x;        sy = y;        break;
        case 1:  sx = y;        sy = last - x; break;
        case 2:  sx = last - x; sy = last - y; break;
        case 3:  sx = last - y; sy = x;        break;
    }

    uint8_t zx = (uint8_t)(sx * side / TOF_OUT_SIDE);
    uint8_t zy = (uint8_t)(sy * side / TOF_OUT_SIDE);
    return (uint8_t)(zy * side + (side - 1 - zx));
}

// ----------------------------------------------------------------------------
// Range
// ----------------------------------------------------------------------------

static inline void tofRangeReset(TofRangeTracker& tracker) {
    tracker.primed = false;
    tracker.nearQ = 0;
    tracker.farQ = (int32_t)TOF_RANGE_LIMIT_MM << TOF_RANGE_FRACTION_BITS;
}

// Follow the nearest and farthest valid zone of one more frame.
static inline void tofRangeFollow(TofRangeTracker& tracker, const TofZones& zones) {
    int32_t nearest = 0, farthest = 0;
    bool any = false;
    uint8_t count = (uint8_t)(zones.side * zones.side);
    for (uint8_t i = 0; i < count; i++) {
        if (!zones.valid[i]) continue;
        int32_t mm = zones.mm[i];
        if (mm < 0) mm = 0;
        if (mm > TOF_RANGE_LIMIT_MM) mm = TOF_RANGE_LIMIT_MM;
        if (!any || mm < nearest) nearest = mm;
        if (!any || mm > farthest) farthest = mm;
        any = true;
    }
    if (!any) return;                   // nothing in view: keep the limits

    int32_t nearQ = nearest << TOF_RANGE_FRACTION_BITS;
    int32_t farQ = farthest << TOF_RANGE_FRACTION_BITS;
    if (!tracker.primed) {
        tracker.nearQ = nearQ;
        tracker.farQ = farQ;
        tracker.primed = true;
        return;
    }
    if (nearQ < tracker.nearQ) tracker.nearQ = nearQ;
    else tracker.nearQ += (nearQ - tracker.nearQ) >> TOF_RELAX_SHIFT;
    if (farQ > tracker.farQ) tracker.farQ = farQ;
    else tracker.farQ -= (tracker.farQ - farQ) >> TOF_RELAX_SHIFT;
}

// The limits to draw with: the tracker's under auto range, the fixed pair
// otherwise, and in either case at least TOF_MIN_SPAN_MM apart.
static inline TofLimits tofLimits(const TofView& view, const TofRangeTracker& tracker) {
    int32_t nearMm, farMm;
    if (view.autoRange && tracker.primed) {
        nearMm = tracker.nearQ >> TOF_RANGE_FRACTION_BITS;
        farMm = (tracker.farQ + ((1 << TOF_RANGE_FRACTION_BITS) - 1)) >> TOF_RANGE_FRACTION_BITS;
    } else if (view.autoRange) {
        nearMm = 0;
        farMm = TOF_RANGE_LIMIT_MM;
    } else {
        nearMm = view.rangeMinMm;
        farMm = view.rangeMaxMm;
    }
    if (nearMm > TOF_RANGE_LIMIT_MM - TOF_MIN_SPAN_MM) nearMm = TOF_RANGE_LIMIT_MM - TOF_MIN_SPAN_MM;
    if (farMm < nearMm + TOF_MIN_SPAN_MM) farMm = nearMm + TOF_MIN_SPAN_MM;
    TofLimits limits = { (int16_t)nearMm, (int16_t)farMm };
    return limits;
}

// Where a distance lies between the limits: 0 at or before the near limit,
// 255 at or beyond the far one. No valid target counts as far.
static inline uint8_t tofPlace(int16_t mm, bool valid, const TofLimits& limits) {
    if (!valid || mm >= limits.farMm) return 255;
    if (mm <= limits.nearMm) return 0;
    int32_t span = limits.farMm - limits.nearMm;
    return (uint8_t)(((int32_t)(mm - limits.nearMm) * 255 + span / 2) / span);
}

// ----------------------------------------------------------------------------
// Palettes
// ----------------------------------------------------------------------------

// A colour at a position along a palette; positions run 0 to 65535.
struct TofStop {
    uint16_t at;
    uint8_t r, g, b;
};

// The first four are the palettes of ltp_thermal_source/palettes.py, stop for
// stop, so that the two sensors look alike on the same display.
static const TofStop TOF_STOPS_IRONBOW[] = {
    {     0,   0,   0,   0 },
    { 13107,   0,   0, 128 },      // 0.2
    { 26214, 128,   0, 128 },      // 0.4
    { 39321, 192,   0,   0 },      // 0.6
    { 52428, 255, 192,   0 },      // 0.8
    { 65535, 255, 255, 255 },
};
static const TofStop TOF_STOPS_HEAT[] = {
    {     0,   0,   0,   0 },
    { 21627, 192,   0,   0 },      // 0.33
    { 43253, 255, 192,   0 },      // 0.66
    { 65535, 255, 255, 255 },
};
static const TofStop TOF_STOPS_GRAYSCALE[] = {
    {     0,   0,   0,   0 },
    { 65535, 255, 255, 255 },
};
static const TofStop TOF_STOPS_ARCTIC[] = {
    {     0,   0,   0, 128 },
    { 16384,   0, 128, 255 },      // 0.25
    { 32768, 255, 255, 255 },      // 0.5
    { 49151, 255, 255,   0 },      // 0.75
    { 65535, 255,   0,   0 },
};
// Not in the thermal source: every distance a different hue, far blue, near
// red. It has no dark end, so an empty scene is solid blue.
static const TofStop TOF_STOPS_RAINBOW[] = {
    {     0,   0,   0, 255 },
    { 16384,   0, 255, 255 },
    { 32768,   0, 255,   0 },
    { 49151, 255, 255,   0 },
    { 65535, 255,   0,   0 },
};

struct TofPaletteDef {
    const TofStop* stops;
    uint8_t count;
};

#define TOF_STOP_COUNT(a) ((uint8_t)(sizeof(a) / sizeof((a)[0])))
static const TofPaletteDef TOF_PALETTES[TOF_PALETTE_COUNT] = {
    { TOF_STOPS_IRONBOW,   TOF_STOP_COUNT(TOF_STOPS_IRONBOW) },
    { TOF_STOPS_HEAT,      TOF_STOP_COUNT(TOF_STOPS_HEAT) },
    { TOF_STOPS_GRAYSCALE, TOF_STOP_COUNT(TOF_STOPS_GRAYSCALE) },
    { TOF_STOPS_ARCTIC,    TOF_STOP_COUNT(TOF_STOPS_ARCTIC) },
    { TOF_STOPS_RAINBOW,   TOF_STOP_COUNT(TOF_STOPS_RAINBOW) },
};

// One channel between two stops. Rounded down, as int() does in the Python
// palettes; the sum is never negative, so the division is a floor.
static inline uint8_t tofBlend(uint8_t from, uint8_t to, uint32_t part, uint32_t whole) {
    int32_t scaled = (int32_t)from * (int32_t)whole + ((int32_t)to - from) * (int32_t)part;
    return (uint8_t)(scaled / (int32_t)whole);
}

// Colour at `level` along a palette: 0 is its first stop, 255 its last.
static inline void tofPaletteColour(uint8_t palette, uint8_t level, uint8_t rgb[3]) {
    const TofPaletteDef& def = TOF_PALETTES[palette < TOF_PALETTE_COUNT ? palette : 0];
    uint32_t at = (uint32_t)level * 257;            // 0-255 onto 0-65535
    uint8_t i = 1;
    while (i < def.count - 1 && at > def.stops[i].at) i++;
    const TofStop& a = def.stops[i - 1];
    const TofStop& b = def.stops[i];
    uint32_t whole = (uint32_t)b.at - a.at;
    uint32_t part = at > a.at ? at - a.at : 0;
    if (part > whole) part = whole;
    rgb[0] = tofBlend(a.r, b.r, part, whole);
    rgb[1] = tofBlend(a.g, b.g, part, whole);
    rgb[2] = tofBlend(a.b, b.b, part, whole);
}

// ----------------------------------------------------------------------------
// The frame
// ----------------------------------------------------------------------------

// Draw one ranging frame. Returns the limits it was drawn with.
static inline TofLimits tofRender(const TofZones& zones, const TofView& view,
                                  TofRangeTracker& tracker,
                                  uint8_t out[TOF_OUT_PIXELS][3]) {
    if (view.autoRange) tofRangeFollow(tracker, zones);
    TofLimits limits = tofLimits(view, tracker);

    for (uint8_t y = 0; y < TOF_OUT_SIDE; y++) {
        for (uint8_t x = 0; x < TOF_OUT_SIDE; x++) {
            uint8_t zone = tofZoneIndex(x, y, zones.side, view.rotation, view.mirror);
            uint8_t place = tofPlace(zones.mm[zone], zones.valid[zone] != 0, limits);
            // The palettes run dark to bright; near is the bright end.
            uint8_t level = view.invert ? place : (uint8_t)(255 - place);
            uint8_t* pixel = out[y * TOF_OUT_SIDE + x];
            tofPaletteColour(view.palette, level, pixel);
            if (view.brightness != 255) {
                for (uint8_t c = 0; c < 3; c++) {
                    pixel[c] = (uint8_t)((uint16_t)pixel[c] * view.brightness / 255);
                }
            }
        }
    }
    return limits;
}

#endif // TOF_IMAGE_H
