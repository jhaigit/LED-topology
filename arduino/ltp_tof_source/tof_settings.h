/**
 * LTP ToF Source - settings and the controls that change them
 *
 * Touches no hardware and knows nothing of JSON: the control channel and the
 * USB console both go through tofGet() and tofSet(), so a value is checked
 * the same way whichever route it came by.
 *
 * Needs DEVICE_NAME_MAXLEN, DEVICE_NAME_DEFAULT and the TOF_MAX_RATE_*
 * limits from config.h.
 */

#ifndef TOF_SETTINGS_H
#define TOF_SETTINGS_H

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "tof_image.h"

// ----------------------------------------------------------------------------
// The settings, as kept in flash
// ----------------------------------------------------------------------------

#define TOF_SETTINGS_MAGIC      0x7F0F
#define TOF_SETTINGS_VERSION    1

enum : uint8_t { TOF_ORDER_CLOSEST, TOF_ORDER_STRONGEST, TOF_ORDER_COUNT };

#define TOF_SIDE_4X4            4
#define TOF_SIDE_8X8            8
#define TOF_SHARPENER_MAX       99      // percent; the driver's limit
// The sensor's own default: "14% sharpener (default value)" in ST's datasheet
// (DS13754 rev 13), and 38/255 in the default configuration of the driver
// SparkFun's library carries.
#define TOF_SHARPENER_DEFAULT   14
#define TOF_BRIGHTNESS_FULL     100     // master_brightness 1.0, in percent

struct TofSettings {
    uint16_t magic;
    uint8_t version;
    char name[DEVICE_NAME_MAXLEN + 1];
    uint8_t palette;            // TOF_PALETTE_*
    uint8_t invert;
    uint8_t autoRange;
    uint16_t rangeMinMm;
    uint16_t rangeMaxMm;
    uint8_t rotation;           // quarter turns clockwise, 0-3
    uint8_t mirror;
    uint8_t brightnessPct;      // master_brightness x 100
    uint8_t zonesPerSide;       // TOF_SIDE_4X4 or TOF_SIDE_8X8
    uint8_t rateHz;
    uint8_t sharpenerPct;
    uint8_t targetOrder;        // TOF_ORDER_*
};

static inline uint8_t tofMaxRate(uint8_t zonesPerSide) {
    return zonesPerSide == TOF_SIDE_4X4 ? TOF_MAX_RATE_4X4_HZ : TOF_MAX_RATE_8X8_HZ;
}

static inline void tofDefaults(TofSettings& s) {
    memset(&s, 0, sizeof(s));
    s.magic = TOF_SETTINGS_MAGIC;
    s.version = TOF_SETTINGS_VERSION;
    strncpy(s.name, DEVICE_NAME_DEFAULT, DEVICE_NAME_MAXLEN);
    s.palette = TOF_PALETTE_IRONBOW;
    s.invert = 0;
    // Auto range on, as in the thermal source: there is a picture whatever
    // the sensor is pointed at.
    s.autoRange = 1;
    s.rangeMinMm = 0;
    s.rangeMaxMm = 2000;
    s.rotation = 0;
    s.mirror = 0;
    s.brightnessPct = TOF_BRIGHTNESS_FULL;
    s.zonesPerSide = TOF_SIDE_8X8;
    s.rateHz = TOF_MAX_RATE_8X8_HZ;
    s.sharpenerPct = TOF_SHARPENER_DEFAULT;
    s.targetOrder = TOF_ORDER_STRONGEST;    // the sensor's own default
}

static inline bool tofStoredValid(const TofSettings& s) {
    return s.magic == TOF_SETTINGS_MAGIC && s.version == TOF_SETTINGS_VERSION;
}

// Bring every field into range. Stored settings pass through here, so a
// damaged blob cannot put the sensor or the image code out of bounds.
static inline void tofSanitize(TofSettings& s) {
    s.name[DEVICE_NAME_MAXLEN] = '\0';
    if (s.name[0] == '\0') strncpy(s.name, DEVICE_NAME_DEFAULT, DEVICE_NAME_MAXLEN);
    if (s.palette >= TOF_PALETTE_COUNT) s.palette = TOF_PALETTE_IRONBOW;
    s.invert = s.invert ? 1 : 0;
    s.autoRange = s.autoRange ? 1 : 0;
    if (s.rangeMinMm > TOF_RANGE_LIMIT_MM) s.rangeMinMm = TOF_RANGE_LIMIT_MM;
    if (s.rangeMaxMm > TOF_RANGE_LIMIT_MM) s.rangeMaxMm = TOF_RANGE_LIMIT_MM;
    s.rotation &= 3;
    s.mirror = s.mirror ? 1 : 0;
    if (s.brightnessPct > TOF_BRIGHTNESS_FULL) s.brightnessPct = TOF_BRIGHTNESS_FULL;
    if (s.zonesPerSide != TOF_SIDE_4X4) s.zonesPerSide = TOF_SIDE_8X8;
    if (s.rateHz < 1) s.rateHz = 1;
    if (s.rateHz > tofMaxRate(s.zonesPerSide)) s.rateHz = tofMaxRate(s.zonesPerSide);
    if (s.sharpenerPct > TOF_SHARPENER_MAX) s.sharpenerPct = TOF_SHARPENER_MAX;
    if (s.targetOrder >= TOF_ORDER_COUNT) s.targetOrder = TOF_ORDER_STRONGEST;
}

// The part of the settings the image code works from.
static inline TofView tofView(const TofSettings& s) {
    TofView view;
    view.palette = s.palette;
    view.invert = s.invert != 0;
    view.autoRange = s.autoRange != 0;
    view.rangeMinMm = s.rangeMinMm;
    view.rangeMaxMm = s.rangeMaxMm;
    view.rotation = s.rotation;
    view.mirror = s.mirror != 0;
    view.brightness = (uint8_t)(((uint16_t)s.brightnessPct * 255 + TOF_BRIGHTNESS_FULL / 2)
                                / TOF_BRIGHTNESS_FULL);
    return view;
}

// ----------------------------------------------------------------------------
// Controls
// ----------------------------------------------------------------------------

enum TofControlId : uint8_t {
    TC_PALETTE,
    TC_AUTO_RANGE,
    TC_RANGE_MIN,
    TC_RANGE_MAX,
    TC_INVERT,
    TC_BRIGHTNESS,
    TC_ROTATION,
    TC_MIRROR,
    TC_RESOLUTION,
    TC_RATE,
    TC_SHARPENER,
    TC_TARGET_ORDER,
    TC_SENSOR_STATUS,
    TC_COUNT
};

enum TofControlType : uint8_t { TOF_BOOLEAN, TOF_NUMBER, TOF_ENUM, TOF_STRING };

struct TofOption {
    const char* value;          // what goes over the wire; enum values are text
    const char* label;
};

struct TofControlDef {
    const char* id;
    const char* name;
    const char* description;
    TofControlType type;
    const char* group;
    double minValue;            // numbers only
    double maxValue;
    double step;
    const char* unit;
    const TofOption* options;   // enums only, in the order of their stored value
    uint8_t numOptions;
    bool readonly;
};

static const TofOption TOF_OPTIONS_PALETTE[] = {
    { "ironbow", "Ironbow" }, { "heat", "Heat" }, { "grayscale", "Grayscale" },
    { "arctic", "Arctic" }, { "rainbow", "Rainbow" },
};
static const TofOption TOF_OPTIONS_ROTATION[] = {
    { "0", "0" }, { "90", "90" }, { "180", "180" }, { "270", "270" },
};
static const TofOption TOF_OPTIONS_RESOLUTION[] = {
    { "8x8", "8 x 8, to 15 Hz" }, { "4x4", "4 x 4, to 60 Hz" },
};
static const TofOption TOF_OPTIONS_ORDER[] = {
    { "closest", "Closest" }, { "strongest", "Strongest" },
};

#define TOF_OPTION_COUNT(a) ((uint8_t)(sizeof(a) / sizeof((a)[0])))

// In the order of TofControlId.
static const TofControlDef TOF_CONTROLS[TC_COUNT] = {
    { "palette", "Palette", "Colours that distance is shown in",
      TOF_ENUM, "output", 0, 0, 0, "", TOF_OPTIONS_PALETTE, TOF_OPTION_COUNT(TOF_OPTIONS_PALETTE), false },
    { "auto_range", "Auto Range", "Fit the colours to the nearest and farthest thing in view",
      TOF_BOOLEAN, "input", 0, 0, 0, "", nullptr, 0, false },
    { "range_min", "Range Min", "Distance shown as nearest when Auto Range is off",
      TOF_NUMBER, "input", 0, TOF_RANGE_LIMIT_MM, 10, "mm", nullptr, 0, false },
    { "range_max", "Range Max", "Distance shown as farthest when Auto Range is off",
      TOF_NUMBER, "input", 0, TOF_RANGE_LIMIT_MM, 10, "mm", nullptr, 0, false },
    { "invert", "Invert", "Far is the bright end of the palette instead of near",
      TOF_BOOLEAN, "output", 0, 0, 0, "", nullptr, 0, false },
    { "master_brightness", "Master Brightness", "Global brightness multiplier",
      TOF_NUMBER, "output", 0.0, 1.0, 0.05, "", nullptr, 0, false },
    { "rotation", "Rotation", "Turn the picture clockwise, in degrees",
      TOF_ENUM, "output", 0, 0, 0, "", TOF_OPTIONS_ROTATION, TOF_OPTION_COUNT(TOF_OPTIONS_ROTATION), false },
    { "mirror", "Mirror", "Flip the picture left to right",
      TOF_BOOLEAN, "output", 0, 0, 0, "", nullptr, 0, false },
    { "resolution", "Resolution", "Zones the sensor ranges; the output stays 8 x 8",
      TOF_ENUM, "input", 0, 0, 0, "", TOF_OPTIONS_RESOLUTION, TOF_OPTION_COUNT(TOF_OPTIONS_RESOLUTION), false },
    { "rate", "Frame Rate", "Ranging frames per second: up to 15 at 8 x 8, 60 at 4 x 4",
      TOF_NUMBER, "input", 1, TOF_MAX_RATE_4X4_HZ, 1, "Hz", nullptr, 0, false },
    { "sharpener", "Sharpener", "How hard the sensor separates neighbouring zones at an edge",
      TOF_NUMBER, "input", 0, TOF_SHARPENER_MAX, 1, "%", nullptr, 0, false },
    { "target_order", "Target Order", "Which target a zone reports when it sees more than one",
      TOF_ENUM, "input", 0, 0, 0, "", TOF_OPTIONS_ORDER, TOF_OPTION_COUNT(TOF_OPTIONS_ORDER), false },
    { "sensor_status", "Sensor", "What the VL53L5CX is doing",
      TOF_STRING, "general", 0, 0, 0, "", nullptr, 0, true },
};

static inline int tofFindControl(const char* id) {
    for (int i = 0; i < TC_COUNT; i++) {
        if (strcmp(TOF_CONTROLS[i].id, id) == 0) return i;
    }
    return -1;
}

// The largest value `rate` takes right now: it depends on the resolution.
static inline double tofControlMax(const TofSettings& s, TofControlId id) {
    if (id == TC_RATE) return tofMaxRate(s.zonesPerSide);
    return TOF_CONTROLS[id].maxValue;
}

// ----------------------------------------------------------------------------
// Values
// ----------------------------------------------------------------------------

struct TofValue {
    enum Kind : uint8_t { NONE, BOOLEAN, NUMBER, TEXT } kind;
    bool boolean;
    double number;
    const char* text;
};

static inline TofValue tofBoolean(bool b) { TofValue v = { TofValue::BOOLEAN, b, 0, nullptr }; return v; }
static inline TofValue tofNumber(double n) { TofValue v = { TofValue::NUMBER, false, n, nullptr }; return v; }
static inline TofValue tofText(const char* t) { TofValue v = { TofValue::TEXT, false, 0, t }; return v; }

// Set by the sketch: the text of the read-only sensor_status control.
static const char* tofSensorStatusText = "not started";

static inline TofValue tofGet(const TofSettings& s, TofControlId id) {
    switch (id) {
        case TC_PALETTE:       return tofText(TOF_OPTIONS_PALETTE[s.palette].value);
        case TC_AUTO_RANGE:    return tofBoolean(s.autoRange != 0);
        case TC_RANGE_MIN:     return tofNumber(s.rangeMinMm);
        case TC_RANGE_MAX:     return tofNumber(s.rangeMaxMm);
        case TC_INVERT:        return tofBoolean(s.invert != 0);
        case TC_BRIGHTNESS:    return tofNumber(s.brightnessPct / (double)TOF_BRIGHTNESS_FULL);
        case TC_ROTATION:      return tofText(TOF_OPTIONS_ROTATION[s.rotation].value);
        case TC_MIRROR:        return tofBoolean(s.mirror != 0);
        case TC_RESOLUTION:    return tofText(TOF_OPTIONS_RESOLUTION[s.zonesPerSide == TOF_SIDE_4X4 ? 1 : 0].value);
        case TC_RATE:          return tofNumber(s.rateHz);
        case TC_SHARPENER:     return tofNumber(s.sharpenerPct);
        case TC_TARGET_ORDER:  return tofText(TOF_OPTIONS_ORDER[s.targetOrder].value);
        case TC_SENSOR_STATUS: return tofText(tofSensorStatusText);
        default: break;
    }
    TofValue none = { TofValue::NONE, false, 0, nullptr };
    return none;
}

// What else has to happen after a control changed.
#define TOF_EFFECT_SENSOR   0x01    // the sensor has to be set up again
#define TOF_EFFECT_ADVERT   0x02    // the mDNS advertisement shows this value
#define TOF_EFFECT_RANGE    0x04    // auto range starts afresh

enum TofSetResult : uint8_t { TOF_SET_OK, TOF_SET_INVALID, TOF_SET_READONLY };

#define TOF_MESSAGE_SIZE 96

static inline bool tofAsBoolean(const TofValue& v, bool* out) {
    if (v.kind == TofValue::BOOLEAN) { *out = v.boolean; return true; }
    if (v.kind == TofValue::NUMBER && (v.number == 0 || v.number == 1)) { *out = v.number == 1; return true; }
    if (v.kind == TofValue::TEXT && v.text) {
        if (!strcmp(v.text, "true") || !strcmp(v.text, "on") || !strcmp(v.text, "1")) { *out = true; return true; }
        if (!strcmp(v.text, "false") || !strcmp(v.text, "off") || !strcmp(v.text, "0")) { *out = false; return true; }
    }
    return false;
}

static inline bool tofAsNumber(const TofValue& v, double* out) {
    if (v.kind == TofValue::NUMBER) { *out = v.number; return true; }
    if (v.kind == TofValue::TEXT && v.text && v.text[0]) {
        char* end = nullptr;
        double n = strtod(v.text, &end);
        if (end && *end == '\0') { *out = n; return true; }
    }
    return false;
}

// Index of the option a value names, or -1. A number names the option whose
// text is that number, so rotation takes 90 as well as "90".
static inline int tofAsOption(const TofControlDef& def, const TofValue& v) {
    char text[16];
    const char* wanted = v.text;
    if (v.kind == TofValue::NUMBER) {
        snprintf(text, sizeof(text), "%ld", (long)v.number);
        if ((double)(long)v.number != v.number) return -1;
        wanted = text;
    } else if (v.kind != TofValue::TEXT || !wanted) {
        return -1;
    }
    for (uint8_t i = 0; i < def.numOptions; i++) {
        if (strcmp(def.options[i].value, wanted) == 0) return i;
    }
    return -1;
}

// Change one control. On TOF_SET_INVALID `message` says why; on TOF_SET_OK
// `effects` gains the TOF_EFFECT_* bits of what else must follow.
static inline TofSetResult tofSet(TofSettings& s, TofControlId id, const TofValue& value,
                                  uint8_t* effects, char message[TOF_MESSAGE_SIZE]) {
    const TofControlDef& def = TOF_CONTROLS[id];
    message[0] = '\0';
    if (def.readonly) {
        snprintf(message, TOF_MESSAGE_SIZE, "%s is read-only", def.id);
        return TOF_SET_READONLY;
    }

    if (def.type == TOF_BOOLEAN) {
        bool b;
        if (!tofAsBoolean(value, &b)) {
            snprintf(message, TOF_MESSAGE_SIZE, "%s takes true or false", def.id);
            return TOF_SET_INVALID;
        }
        switch (id) {
            case TC_AUTO_RANGE:
                if (b && !s.autoRange) *effects |= TOF_EFFECT_RANGE;
                s.autoRange = b;
                break;
            case TC_INVERT: s.invert = b; break;
            case TC_MIRROR: s.mirror = b; break;
            default: break;
        }
        return TOF_SET_OK;
    }

    if (def.type == TOF_ENUM) {
        int option = tofAsOption(def, value);
        if (option < 0) {
            snprintf(message, TOF_MESSAGE_SIZE, "%s is not one of the options of %s",
                     value.kind == TofValue::TEXT && value.text ? value.text : "that value", def.id);
            return TOF_SET_INVALID;
        }
        switch (id) {
            case TC_PALETTE:  s.palette = (uint8_t)option; break;
            case TC_ROTATION: s.rotation = (uint8_t)option; break;
            case TC_RESOLUTION: {
                uint8_t side = option == 1 ? TOF_SIDE_4X4 : TOF_SIDE_8X8;
                if (side != s.zonesPerSide) {
                    s.zonesPerSide = side;
                    *effects |= TOF_EFFECT_SENSOR;
                    // 8 x 8 cannot keep a rate that only 4 x 4 reaches.
                    if (s.rateHz > tofMaxRate(side)) {
                        s.rateHz = tofMaxRate(side);
                        *effects |= TOF_EFFECT_ADVERT;
                    }
                }
                break;
            }
            case TC_TARGET_ORDER:
                if (s.targetOrder != option) *effects |= TOF_EFFECT_SENSOR;
                s.targetOrder = (uint8_t)option;
                break;
            default: break;
        }
        return TOF_SET_OK;
    }

    // Numbers.
    double n;
    if (!tofAsNumber(value, &n)) {
        snprintf(message, TOF_MESSAGE_SIZE, "%s takes a number", def.id);
        return TOF_SET_INVALID;
    }
    double maxValue = tofControlMax(s, id);
    if (!(n >= def.minValue && n <= maxValue)) {    // written so that NaN fails
        if (id == TC_RATE && n > maxValue && n <= def.maxValue) {
            snprintf(message, TOF_MESSAGE_SIZE,
                     "8x8 ranges at %d Hz at most; set resolution to 4x4 for up to %d",
                     TOF_MAX_RATE_8X8_HZ, TOF_MAX_RATE_4X4_HZ);
        } else {
            snprintf(message, TOF_MESSAGE_SIZE, "%s must be between %g and %g",
                     def.id, def.minValue, maxValue);
        }
        return TOF_SET_INVALID;
    }
    switch (id) {
        case TC_RANGE_MIN: s.rangeMinMm = (uint16_t)(n + 0.5); break;
        case TC_RANGE_MAX: s.rangeMaxMm = (uint16_t)(n + 0.5); break;
        case TC_BRIGHTNESS: s.brightnessPct = (uint8_t)(n * TOF_BRIGHTNESS_FULL + 0.5); break;
        case TC_RATE: {
            uint8_t rate = (uint8_t)(n + 0.5);
            if (rate != s.rateHz) *effects |= TOF_EFFECT_SENSOR | TOF_EFFECT_ADVERT;
            s.rateHz = rate;
            break;
        }
        case TC_SHARPENER: {
            uint8_t percent = (uint8_t)(n + 0.5);
            if (percent != s.sharpenerPct) *effects |= TOF_EFFECT_SENSOR;
            s.sharpenerPct = percent;
            break;
        }
        default: break;
    }
    return TOF_SET_OK;
}

// The device name: printable ASCII, cut to DEVICE_NAME_MAXLEN. False if
// nothing printable was given.
static inline bool tofSetName(TofSettings& s, const char* name) {
    char clean[DEVICE_NAME_MAXLEN + 1];
    size_t n = 0;
    while (*name == ' ') name++;
    for (; *name && n < DEVICE_NAME_MAXLEN; name++) {
        if (*name >= 0x20 && *name < 0x7F) clean[n++] = *name;
    }
    while (n > 0 && clean[n - 1] == ' ') n--;
    if (n == 0) return false;
    clean[n] = '\0';
    strcpy(s.name, clean);
    return true;
}

// A name that can be an mDNS host name: lower case letters, digits and
// hyphens ("VL53L5CX ToF" becomes "vl53l5cx-tof").
static inline void tofHostName(const char* name, char* out, size_t outSize) {
    size_t n = 0;
    bool hyphen = true;     // no hyphen first, and no two in a row
    for (; *name && n < outSize - 1; name++) {
        char c = *name;
        if (c >= 'A' && c <= 'Z') c = (char)(c - 'A' + 'a');
        if ((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9')) {
            out[n++] = c;
            hyphen = false;
        } else if (!hyphen) {
            out[n++] = '-';
            hyphen = true;
        }
    }
    while (n > 0 && out[n - 1] == '-') n--;
    if (n == 0) n = (size_t)snprintf(out, outSize, "ltp-tof");
    out[n] = '\0';
}

#endif // TOF_SETTINGS_H
