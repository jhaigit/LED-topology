// Stand-in: the reason for the last restart is what TOF_HOST_RESET_REASON
// says ("wdt", "sw"; anything else, or nothing, is power-on).
#ifndef TOF_HOST_ESP_SYSTEM_H
#define TOF_HOST_ESP_SYSTEM_H

#include <stdlib.h>
#include <string.h>

typedef enum {
    ESP_RST_UNKNOWN, ESP_RST_POWERON, ESP_RST_EXT, ESP_RST_SW, ESP_RST_PANIC,
    ESP_RST_INT_WDT, ESP_RST_TASK_WDT, ESP_RST_WDT, ESP_RST_DEEPSLEEP,
    ESP_RST_BROWNOUT, ESP_RST_SDIO, ESP_RST_USB,
} esp_reset_reason_t;

inline esp_reset_reason_t esp_reset_reason() {
    const char* reason = getenv("TOF_HOST_RESET_REASON");
    if (reason && strcmp(reason, "wdt") == 0) return ESP_RST_TASK_WDT;
    if (reason && strcmp(reason, "sw") == 0) return ESP_RST_SW;
    return ESP_RST_POWERON;
}

#endif
