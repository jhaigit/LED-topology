// Stand-in: the reason for the last restart is what TOF_HOST_RESET_REASON
// says: "wdt" (loop()'s watchdog), "sw", "int_wdt", "rtc_wdt", "unknown";
// anything else, or nothing, is power-on. The numbers are the core's.
#ifndef TOF_HOST_ESP_SYSTEM_H
#define TOF_HOST_ESP_SYSTEM_H

#include <stdlib.h>
#include <string.h>

typedef enum {
    ESP_RST_UNKNOWN, ESP_RST_POWERON, ESP_RST_EXT, ESP_RST_SW, ESP_RST_PANIC,
    ESP_RST_INT_WDT, ESP_RST_TASK_WDT, ESP_RST_WDT, ESP_RST_DEEPSLEEP,
    ESP_RST_BROWNOUT, ESP_RST_SDIO, ESP_RST_USB,
} esp_reset_reason_t;

// One restart as the board would report it: the core's reason and the chip's
// code (soc/esp32c6/include/soc/reset_reasons.h) that the core made it from.
struct HostRestart { const char* name; esp_reset_reason_t reason; int chipCode; };

inline const HostRestart& hostLastRestart() {
    static const HostRestart known[] = {
        { "power-on", ESP_RST_POWERON,  0x01 },
        { "wdt",      ESP_RST_TASK_WDT, 0x07 },
        { "sw",       ESP_RST_SW,       0x0C },
        { "int_wdt",  ESP_RST_INT_WDT,  0x08 },
        { "rtc_wdt",  ESP_RST_WDT,      0x09 },
        { "unknown",  ESP_RST_UNKNOWN,  0x13 },
    };
    const char* wanted = getenv("TOF_HOST_RESET_REASON");
    for (const HostRestart& restart : known) {
        if (wanted && strcmp(wanted, restart.name) == 0) return restart;
    }
    return known[0];
}

inline esp_reset_reason_t esp_reset_reason() { return hostLastRestart().reason; }

#endif
