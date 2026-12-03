// Stand-in for SparkFun's VL53L5CX library: the same calls, answered by the
// sensor the harness makes up (tof_source_host_harness.cpp). Only what
// tof_sensor.h uses.

#ifndef TOF_HOST_SPARKFUN_VL53L5CX_H
#define TOF_HOST_SPARKFUN_VL53L5CX_H

#include "Arduino.h"
#include "Wire.h"

#define VL53L5CX_RESOLUTION_8X8         64
#define VL53L5CX_NB_TARGET_PER_ZONE     1

typedef struct {
    uint8_t nb_target_detected[VL53L5CX_RESOLUTION_8X8];
    int16_t distance_mm[VL53L5CX_RESOLUTION_8X8 * VL53L5CX_NB_TARGET_PER_ZONE];
    uint8_t target_status[VL53L5CX_RESOLUTION_8X8 * VL53L5CX_NB_TARGET_PER_ZONE];
} VL53L5CX_ResultsData;

enum class SF_VL53L5CX_ERROR_TYPE : uint8_t { NO_ERROR, DEVICE_INITIALIZATION_ERROR = 3 };
enum class SF_VL53L5CX_TARGET_ORDER : uint8_t { CLOSEST, STRONGEST, ERROR };

struct SparkFun_VL53L5CX_Error {
    SF_VL53L5CX_ERROR_TYPE lastErrorCode = SF_VL53L5CX_ERROR_TYPE::NO_ERROR;
    uint32_t lastErrorValue = 0;
};

// What the real begin() allocates and never frees; the harness counts them.
struct SparkFun_VL53L5CX_IO { SparkFun_VL53L5CX_IO(); ~SparkFun_VL53L5CX_IO(); };
struct VL53L5CX_Configuration { VL53L5CX_Configuration(); ~VL53L5CX_Configuration(); };

class SparkFun_VL53L5CX {
public:
    SparkFun_VL53L5CX_IO* VL53L5CX_i2c = nullptr;
    VL53L5CX_Configuration* Dev = nullptr;
    SparkFun_VL53L5CX_Error lastError;

    bool begin(uint8_t address, TwoWire& wire);
    void setWireMaxPacketSize(uint8_t size);
    bool setResolution(uint8_t resolution);
    bool setRangingFrequency(uint8_t hz);
    bool setSharpenerPercent(uint8_t percent);
    bool setTargetOrder(SF_VL53L5CX_TARGET_ORDER order);
    bool startRanging();
    bool stopRanging();
    bool isDataReady();
    bool getRangingData(VL53L5CX_ResultsData* results);
};

#endif
