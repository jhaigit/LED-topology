// Stand-in: the chip's own code for the last restart (see esp_system.h).
#ifndef TOF_HOST_ESP_ROM_SYS_H
#define TOF_HOST_ESP_ROM_SYS_H

#include "esp_system.h"

inline int esp_rom_get_reset_reason(int /*cpu*/) { return hostLastRestart().chipCode; }

#endif
