// Stand-in for NVS: keys and values in a file named by TOF_HOST_NVS, so that
// a second run of the harness finds what the first one saved. Without the
// variable nothing outlives the run. One namespace.

#ifndef TOF_HOST_PREFERENCES_H
#define TOF_HOST_PREFERENCES_H

#include <map>
#include <string>
#include <vector>
#include "Arduino.h"

class Preferences {
public:
    bool begin(const char*, bool readOnlyMode) {
        readOnly = readOnlyMode;
        load();
        return true;
    }
    void end() {}

    size_t putBytes(const char* key, const void* value, size_t length) {
        const uint8_t* bytes = (const uint8_t*)value;
        store[key] = std::vector<uint8_t>(bytes, bytes + length);
        save();
        return length;
    }
    // As on the ESP32: nothing is copied if the stored value is larger.
    size_t getBytes(const char* key, void* buffer, size_t maxLength) {
        auto found = store.find(key);
        if (found == store.end() || found->second.size() > maxLength) return 0;
        memcpy(buffer, found->second.data(), found->second.size());
        return found->second.size();
    }
    size_t putString(const char* key, const char* value) {
        return putBytes(key, value, strlen(value) + 1);
    }
    size_t getString(const char* key, char* buffer, size_t maxLength) {
        size_t length = getBytes(key, buffer, maxLength);
        if (length == 0 && maxLength > 0) buffer[0] = '\0';
        return length;
    }

private:
    bool readOnly = true;
    std::map<std::string, std::vector<uint8_t>> store;

    static const char* path() { return getenv("TOF_HOST_NVS"); }

    void load() {
        store.clear();
        FILE* file = path() ? fopen(path(), "rb") : nullptr;
        if (!file) return;
        for (;;) {
            uint32_t keyLength, valueLength;
            if (fread(&keyLength, sizeof(keyLength), 1, file) != 1) break;
            if (fread(&valueLength, sizeof(valueLength), 1, file) != 1) break;
            std::string key(keyLength, '\0');
            std::vector<uint8_t> value(valueLength);
            if (keyLength && fread(&key[0], 1, keyLength, file) != keyLength) break;
            if (valueLength && fread(value.data(), 1, valueLength, file) != valueLength) break;
            store[key] = value;
        }
        fclose(file);
    }

    void save() {
        if (readOnly || !path()) return;
        FILE* file = fopen(path(), "wb");
        if (!file) return;
        for (const auto& entry : store) {
            uint32_t keyLength = (uint32_t)entry.first.size();
            uint32_t valueLength = (uint32_t)entry.second.size();
            fwrite(&keyLength, sizeof(keyLength), 1, file);
            fwrite(&valueLength, sizeof(valueLength), 1, file);
            fwrite(entry.first.data(), 1, keyLength, file);
            fwrite(entry.second.data(), 1, valueLength, file);
        }
        fclose(file);
        hostLog("nvs saved");
    }
};

#endif
