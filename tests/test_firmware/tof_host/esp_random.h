// Stand-in: a fixed number, so that stream ids are the same on every run.
#ifndef TOF_HOST_ESP_RANDOM_H
#define TOF_HOST_ESP_RANDOM_H
#include <stdint.h>
inline uint32_t esp_random() { return 0x5eed0000u; }
#endif
