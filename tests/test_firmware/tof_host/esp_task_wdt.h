// Stand-in for the task watchdog. The harness plays the watchdog itself: once
// the sketch has enabled it, a pass through loop() that takes longer than the
// configured limit ends the run with "HOST: watchdog fired".
#ifndef TOF_HOST_ESP_TASK_WDT_H
#define TOF_HOST_ESP_TASK_WDT_H

#include <stdint.h>

typedef int esp_err_t;
#define ESP_OK 0

typedef struct {
    uint32_t timeout_ms;
    uint32_t idle_core_mask;
    bool trigger_panic;
} esp_task_wdt_config_t;

esp_err_t esp_task_wdt_reconfigure(const esp_task_wdt_config_t* config);
esp_err_t esp_task_wdt_init(const esp_task_wdt_config_t* config);
void enableLoopWDT();

#endif
