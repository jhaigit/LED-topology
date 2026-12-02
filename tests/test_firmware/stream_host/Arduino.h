// The little of Arduino.h the ltp_stream_serial sketch itself needs, so that
// the whole sketch - protocol, controls, frame logic - can be compiled for
// the host with a stand-in for the board (platform_host.h) and run by
// stream_host_harness.cpp. Builds on the stub the parser tests use.

#ifndef STREAM_HOST_ARDUINO_H
#define STREAM_HOST_ARDUINO_H

#include <cstring>

#include "../arduino_stub/Arduino.h"

// Flash and RAM are one address space here.
#define PROGMEM
#define memcpy_P memcpy
#define strlen_P std::strlen
#define pgm_read_byte(p) (*(const uint8_t*)(p))

#endif // STREAM_HOST_ARDUINO_H
