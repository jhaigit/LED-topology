/**
 * LTP ToF Source - the control channel
 *
 * The source side of LTP, as src/ltp_source/source.py speaks it: one JSON
 * object per line each way.
 *
 *   capability_request  -> capability_response   what the device is, its controls
 *   subscribe           -> subscribe_response    start a stream to callback.host:port
 *   stream_control      -> stream_control_response   stop, pause or start a stream
 *   control_get         -> control_get_response
 *   control_set         -> control_set_response
 *   anything else       -> error
 *
 * A stream belongs to the control connection that subscribed. The controller
 * keeps that connection open for as long as its route runs, so a connection
 * that closes takes its streams with it: a controller that crashed or lost
 * the network does not leave frames going to an address nobody listens on.
 *
 * Sources have no part in the device-auth protocol of the sinks: anyone on
 * the network can subscribe and set controls, as with the Python sources.
 */

#ifndef SOURCE_PROTOCOL_H
#define SOURCE_PROTOCOL_H

#include <Arduino.h>
#include <ArduinoJson.h>
#include "config.h"
#include "build_info.h"
#include "tof_settings.h"

// Error codes of spec/protocol.md, appendix C.
#define LTP_ERR_INVALID_FORMAT  1
#define LTP_ERR_BUSY            2
#define LTP_ERR_NOT_FOUND       4
#define LTP_ERR_INTERNAL        5
#define LTP_ERR_INVALID_VALUE   6
#define LTP_ERR_READONLY        7

#define STREAM_ID_SIZE          12
#define NO_CLIENT               (-1)
#define LARGEST_UDP_PORT        65535

struct TofStream {
    bool used;
    bool active;                // false while paused
    char id[STREAM_ID_SIZE];
    uint8_t ip[4];
    uint16_t port;
    int8_t client;              // the control connection that subscribed
    uint32_t sequence;
    uint32_t framesSent;
    uint32_t sendFailures;
};

class SourceProtocol {
public:
    TofStream streams[MAX_STREAMS];

    void begin(TofSettings* tofSettings, const char* id, uint32_t firstStreamNumber) {
        settings = tofSettings;
        deviceId = id;
        nextStreamNumber = firstStreamNumber;
        memset(streams, 0, sizeof(streams));
    }

    // Answer one message. Writes the reply line, newline included, to `out`
    // and returns its length.
    size_t handleLine(const char* line, int client, char* out, size_t outSize) {
        JsonDocument request;
        JsonDocument reply;
        DeserializationError parseError = deserializeJson(request, line);
        if (parseError || !request.is<JsonObject>()) {
            error(reply, JsonVariantConst(), LTP_ERR_INVALID_FORMAT, "INVALID_FORMAT",
                  "not a JSON object");
            return finish(reply, out, outSize);
        }

        const char* type = request["type"] | "";
        JsonVariantConst seq = request["seq"];
        if (strcmp(type, "capability_request") == 0) capability(reply, seq);
        else if (strcmp(type, "subscribe") == 0) subscribe(request, reply, seq, client);
        else if (strcmp(type, "stream_control") == 0) streamControl(request, reply, seq);
        else if (strcmp(type, "control_get") == 0) controlGet(request, reply, seq);
        else if (strcmp(type, "control_set") == 0) controlSet(request, reply, seq);
        else error(reply, seq, LTP_ERR_INVALID_FORMAT, "INVALID_FORMAT",
                   "message type not supported by this source");
        return finish(reply, out, outSize);
    }

    // The reply to a line that did not fit the line buffer.
    size_t lineTooLong(char* out, size_t outSize) {
        JsonDocument reply;
        error(reply, JsonVariantConst(), LTP_ERR_INVALID_FORMAT, "INVALID_FORMAT",
              "message too long");
        return finish(reply, out, outSize);
    }

    // A control connection closed: its streams end.
    void clientClosed(int client) {
        for (TofStream& stream : streams) {
            if (stream.used && stream.client == client) stream.used = false;
        }
    }

    void dropAllStreams() {
        for (TofStream& stream : streams) stream.used = false;
    }

    int streamCount(bool activeOnly = false) const {
        int count = 0;
        for (const TofStream& stream : streams) {
            if (stream.used && (stream.active || !activeOnly)) count++;
        }
        return count;
    }

    // TOF_EFFECT_* bits of the controls set since the last call.
    uint8_t takeEffects() {
        uint8_t taken = effects;
        effects = 0;
        return taken;
    }

    // True once after a control was changed over the network.
    bool takeChanged() {
        bool taken = changed;
        changed = false;
        return taken;
    }

private:
    TofSettings* settings = nullptr;
    const char* deviceId = "";
    uint32_t nextStreamNumber = 0;
    uint8_t effects = 0;
    bool changed = false;

    static size_t finish(JsonDocument& reply, char* out, size_t outSize) {
        // Room for the newline and the terminator.
        if (measureJson(reply) + 2 > outSize) {
            JsonVariantConst seq = reply["seq"];
            JsonDocument tooBig;
            error(tooBig, seq, LTP_ERR_INTERNAL, "INTERNAL", "reply too large");
            size_t length = serializeJson(tooBig, out, outSize - 1);
            out[length++] = '\n';
            out[length] = '\0';
            return length;
        }
        size_t length = serializeJson(reply, out, outSize - 1);
        out[length++] = '\n';
        out[length] = '\0';
        return length;
    }

    // The general error message, as libltp's error_message() builds it.
    static void error(JsonDocument& reply, JsonVariantConst seq, int code,
                      const char* name, const char* message) {
        reply.clear();
        reply["type"] = "error";
        if (!seq.isNull()) reply["seq"] = seq;
        reply["code"] = code;
        reply["error"] = name;
        reply["message"] = message;
    }

    // A response of the request's own kind that says no. The controller shows
    // such a reply to a subscribe as the reason its route failed.
    static void refuse(JsonDocument& reply, const char* type, JsonVariantConst seq,
                       int code, const char* message) {
        reply.clear();
        reply["type"] = type;
        if (!seq.isNull()) reply["seq"] = seq;
        reply["status"] = "error";
        reply["code"] = code;
        reply["message"] = message;
    }

    static void putValue(JsonObject target, const char* key, const TofControlDef& def,
                         const TofValue& value) {
        switch (value.kind) {
            case TofValue::BOOLEAN: target[key] = value.boolean; break;
            case TofValue::TEXT:    target[key] = value.text; break;
            case TofValue::NUMBER:
                // Whole-number controls go out without a decimal point.
                if (def.step >= 1) target[key] = (long)(value.number + 0.5);
                else target[key] = value.number;
                break;
            default: break;
        }
    }

    static void putNumber(JsonObject target, const char* key, const TofControlDef& def, double n) {
        if (def.step >= 1) target[key] = (long)(n + 0.5);
        else target[key] = n;
    }

    void capability(JsonDocument& reply, JsonVariantConst seq) {
        reply["type"] = "capability_response";
        if (!seq.isNull()) reply["seq"] = seq;
        JsonObject device = reply["device"].to<JsonObject>();
        device["id"] = deviceId;
        device["name"] = (const char*)settings->name;
        device["description"] = DEVICE_DESCRIPTION;
        JsonArray dimensions = device["output_dimensions"].to<JsonArray>();
        dimensions.add(TOF_OUT_SIDE);
        dimensions.add(TOF_OUT_SIDE);
        device["color_format"] = "rgb";
        device["rate"] = settings->rateHz;
        device["mode"] = "stream";
        device["source_type"] = "sensor";
        device["protocol_version"] = PROTOCOL_VERSION;
        device["sensor"] = "VL53L5CX";
        device["firmware_name"] = FIRMWARE_NAME;
        device["firmware_version"] = FIRMWARE_VERSION_TEXT;
        device["git_commit"] = GIT_COMMIT;
        device["build_date"] = BUILD_DATE;

        JsonArray controls = device["controls"].to<JsonArray>();
        for (uint8_t i = 0; i < TC_COUNT; i++) {
            const TofControlDef& def = TOF_CONTROLS[i];
            JsonObject control = controls.add<JsonObject>();
            control["id"] = def.id;
            control["name"] = def.name;
            control["description"] = def.description;
            control["group"] = def.group;
            if (def.readonly) control["readonly"] = true;
            switch (def.type) {
                case TOF_BOOLEAN:
                    control["type"] = "boolean";
                    break;
                case TOF_NUMBER:
                    control["type"] = "number";
                    putNumber(control, "min", def, def.minValue);
                    putNumber(control, "max", def, tofControlMax(*settings, (TofControlId)i));
                    putNumber(control, "step", def, def.step);
                    if (def.unit[0]) control["unit"] = def.unit;
                    break;
                case TOF_ENUM: {
                    control["type"] = "enum";
                    JsonArray options = control["options"].to<JsonArray>();
                    for (uint8_t j = 0; j < def.numOptions; j++) {
                        JsonObject option = options.add<JsonObject>();
                        option["value"] = def.options[j].value;
                        option["label"] = def.options[j].label;
                    }
                    break;
                }
                case TOF_STRING:
                    control["type"] = "string";
                    break;
            }
            putValue(control, "value", def, tofGet(*settings, (TofControlId)i));
        }
    }

    static bool parseIpv4(const char* text, uint8_t ip[4]) {
        unsigned a, b, c, d;
        char extra;
        if (sscanf(text, "%3u.%3u.%3u.%3u%c", &a, &b, &c, &d, &extra) != 4) return false;
        if (a > 255 || b > 255 || c > 255 || d > 255) return false;
        ip[0] = (uint8_t)a; ip[1] = (uint8_t)b; ip[2] = (uint8_t)c; ip[3] = (uint8_t)d;
        return true;
    }

    void subscribe(JsonDocument& request, JsonDocument& reply, JsonVariantConst seq, int client) {
        static const char* const TYPE = "subscribe_response";
        const char* host = request["callback"]["host"] | "";
        long port = request["callback"]["port"] | 0L;
        if (!host[0] || port < 1 || port > LARGEST_UDP_PORT) {
            refuse(reply, TYPE, seq, LTP_ERR_INVALID_FORMAT,
                   "subscribe needs callback.host and callback.port, where the frames are to go");
            return;
        }
        uint8_t ip[4];
        if (!parseIpv4(host, ip)) {
            refuse(reply, TYPE, seq, LTP_ERR_INVALID_FORMAT,
                   "callback.host must be an IPv4 address");
            return;
        }

        // The same connection asking again for the same destination gets the
        // stream it already has.
        TofStream* stream = nullptr;
        for (TofStream& s : streams) {
            if (s.used && s.client == client && s.port == port && memcmp(s.ip, ip, 4) == 0) {
                stream = &s;
                break;
            }
        }
        if (!stream) {
            for (TofStream& s : streams) {
                if (!s.used) { stream = &s; break; }
            }
            if (!stream) {
                refuse(reply, TYPE, seq, LTP_ERR_BUSY, "every stream this source has is in use");
                return;
            }
            memset(stream, 0, sizeof(*stream));
            stream->used = true;
            stream->client = (int8_t)client;
            memcpy(stream->ip, ip, 4);
            stream->port = (uint16_t)port;
            snprintf(stream->id, sizeof(stream->id), "%08lx", (unsigned long)nextStreamNumber++);
        }
        stream->active = true;

        reply["type"] = TYPE;
        if (!seq.isNull()) reply["seq"] = seq;
        reply["status"] = "ok";
        JsonObject actual = reply["actual"].to<JsonObject>();
        JsonArray dimensions = actual["dimensions"].to<JsonArray>();
        dimensions.add(TOF_OUT_SIDE);
        dimensions.add(TOF_OUT_SIDE);
        actual["color"] = "rgb";
        actual["rate"] = settings->rateHz;
        reply["stream_id"] = (const char*)stream->id;
    }

    void streamControl(JsonDocument& request, JsonDocument& reply, JsonVariantConst seq) {
        static const char* const TYPE = "stream_control_response";
        const char* id = request["stream_id"] | "";
        const char* action = request["action"] | "start";
        TofStream* stream = nullptr;
        for (TofStream& s : streams) {
            if (s.used && strcmp(s.id, id) == 0) { stream = &s; break; }
        }

        if (strcmp(action, "stop") == 0) {
            // Stopping a stream that is already gone is not an error: the
            // caller has what it asked for.
            if (stream) stream->used = false;
        } else if (strcmp(action, "pause") == 0 || strcmp(action, "start") == 0) {
            if (!stream) {
                refuse(reply, TYPE, seq, LTP_ERR_NOT_FOUND, "no such stream");
                return;
            }
            stream->active = strcmp(action, "start") == 0;
        } else {
            refuse(reply, TYPE, seq, LTP_ERR_INVALID_FORMAT, "action must be start, stop or pause");
            return;
        }
        reply["type"] = TYPE;
        if (!seq.isNull()) reply["seq"] = seq;
        reply["status"] = "ok";
        reply["stream_id"] = id;
    }

    void controlGet(JsonDocument& request, JsonDocument& reply, JsonVariantConst seq) {
        reply["type"] = "control_get_response";
        if (!seq.isNull()) reply["seq"] = seq;
        reply["status"] = "ok";
        JsonObject values = reply["values"].to<JsonObject>();
        JsonArrayConst ids = request["ids"];
        if (ids.isNull()) {
            for (uint8_t i = 0; i < TC_COUNT; i++) {
                putValue(values, TOF_CONTROLS[i].id, TOF_CONTROLS[i], tofGet(*settings, (TofControlId)i));
            }
            return;
        }
        for (JsonVariantConst id : ids) {
            int index = tofFindControl(id | "");
            if (index < 0) continue;
            putValue(values, TOF_CONTROLS[index].id, TOF_CONTROLS[index],
                     tofGet(*settings, (TofControlId)index));
        }
    }

    void controlSet(JsonDocument& request, JsonDocument& reply, JsonVariantConst seq) {
        static const char* const TYPE = "control_set_response";
        JsonObjectConst wanted = request["values"];
        if (wanted.isNull()) {
            refuse(reply, TYPE, seq, LTP_ERR_INVALID_FORMAT, "control_set needs a values object");
            return;
        }
        reply["type"] = TYPE;
        if (!seq.isNull()) reply["seq"] = seq;
        JsonObject applied = reply["applied"].to<JsonObject>();
        JsonObject errors;
        bool anyError = false;

        // The resolution first, wherever it stands in the message: it decides
        // which rates can be set, and a message that asks for 4x4 and 60 Hz
        // together is to work in either order.
        for (int pass = 0; pass < 2; pass++) {
            for (JsonPairConst pair : wanted) {
                const char* id = pair.key().c_str();
                int index = tofFindControl(id);
                if ((index == TC_RESOLUTION) != (pass == 0)) continue;
                int code = 0;
                char message[TOF_MESSAGE_SIZE];
                if (index < 0) {
                    code = LTP_ERR_NOT_FOUND;
                    snprintf(message, sizeof(message), "Unknown control: %.40s", id);
                } else {
                    JsonVariantConst given = pair.value();
                    TofValue value;
                    if (given.is<bool>()) value = tofBoolean(given.as<bool>());
                    else if (given.is<double>()) value = tofNumber(given.as<double>());
                    else if (given.is<const char*>()) value = tofText(given.as<const char*>());
                    else value = tofText(nullptr);

                    TofSetResult result = tofSet(*settings, (TofControlId)index, value, &effects, message);
                    if (result == TOF_SET_OK) {
                        changed = true;
                        putValue(applied, TOF_CONTROLS[index].id, TOF_CONTROLS[index],
                                 tofGet(*settings, (TofControlId)index));
                    } else {
                        code = result == TOF_SET_READONLY ? LTP_ERR_READONLY : LTP_ERR_INVALID_VALUE;
                    }
                }
                if (code) {
                    if (!anyError) errors = reply["errors"].to<JsonObject>();
                    anyError = true;
                    JsonObject entry = errors[id].to<JsonObject>();
                    entry["code"] = code;
                    entry["message"] = message;     // copied: `message` is a char array
                }
            }
        }
        reply["status"] = anyError ? "partial" : "ok";
    }
};

#endif // SOURCE_PROTOCOL_H
