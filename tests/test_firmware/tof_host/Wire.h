// Stand-in for the I2C bus: the only device on it is the harness's sensor.
#ifndef TOF_HOST_WIRE_H
#define TOF_HOST_WIRE_H

#include "Arduino.h"

class TwoWire {
public:
    size_t setBufferSize(size_t size) { hostLog("wire buffer %zu", size); return size; }
    bool begin(int sda, int scl, uint32_t hz) { hostLog("wire begin sda=%d scl=%d hz=%u", sda, scl, (unsigned)hz); return true; }
    void beginTransmission(uint8_t address) { target = address; }
    uint8_t endTransmission() { return hostI2cAcks(target) ? 0 : 2; }   // 2: address not acknowledged
private:
    uint8_t target = 0;
};
extern TwoWire Wire;

#endif
