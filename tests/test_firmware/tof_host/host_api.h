// What the stand-in Arduino headers need from the host harness
// (tests/test_firmware/tof_source_host_harness.cpp implements these).

#ifndef TOF_HOST_API_H
#define TOF_HOST_API_H

#include <stddef.h>
#include <stdint.h>

uint32_t hostMillis();
void hostDelay(uint32_t ms);
void hostPinMode(int pin, int mode);
void hostPinWrite(int pin, int level);
void hostAttachInterrupt(int pin, void (*isr)());
int hostSerialAvailable();
int hostSerialRead();
void hostSerialWrite(const uint8_t* data, size_t length);
bool hostI2cAcks(uint8_t address);
[[noreturn]] void hostRestart();

// One line on stderr, "HOST: " in front: what the tests read to learn what
// the firmware did to its (absent) hardware.
void hostLog(const char* format, ...) __attribute__((format(printf, 1, 2)));

#endif
