/**
 * LTP ToF Source - configuration
 *
 * An LTP source on WiFi. A Seeed XIAO ESP32-C6 reads a VL53L5CX
 * time-of-flight sensor (8 x 8 zones, distance to about 4 m) and sends every
 * ranging frame to its subscribers as an 8 x 8 RGB image, distance shown as
 * colour. It is to the VL53L5CX what ltp-thermal-source is to the AMG8833,
 * except that the board is the source: no host computer sits between the
 * sensor and the network.
 *
 * CIRCUIT
 *
 * Six wires, no other parts. The carrier's pins are named as printed on it
 * (VIN GND SCL SDA INT LPn); the XIAO is drawn from above, USB-C at the top.
 *
 *                Seeed XIAO ESP32-C6
 *               +--------[USB]-------+
 *      D0 GPIO0 | o                o | 5V
 *      D1 GPIO1 | o                o | GND ------------------ GND
 *      D2 GPIO2 | o -- LPn         o | 3V3 ------------------ VIN
 *     D3 GPIO21 | o -- INT         o | D10
 *     D4 GPIO22 | o -- SDA         o | D9
 *     D5 GPIO23 | o -- SCL         o | D8
 *     D6 GPIO16 | o                o | D7
 *               +--------------------+
 *
 *      XIAO pin          carrier pin   what it is
 *      3V3               VIN           supply, 3.3 V
 *      GND               GND           ground
 *      D5  (GPIO23)      SCL           I2C clock, 400 kHz
 *      D4  (GPIO22)      SDA           I2C data
 *      D3  (GPIO21)      INT           low pulse from the sensor per frame
 *      D2  (GPIO2)       LPn           high = sensor's I2C enabled
 *
 * The four signal wires leave the carrier in the order SCL SDA INT LPn and
 * arrive at D5 D4 D3 D2, four pins in a row and in the same order.
 *
 * Why VIN goes to 3V3 and not to 5V: the ESP32-C6's pins are not 5 V
 * tolerant, and a carrier may pull SDA and SCL up to whatever is on VIN.
 * Fed from 3V3, no carrier can put more than 3.3 V on a pin.
 *
 * What the firmware assumes about the carrier, and what it does not:
 *   - SDA and SCL have pull-ups on the carrier (every VL53L5CX carrier I
 *     know of has them). If yours has none, add 2.2 kohm from each to 3V3.
 *   - INT is open drain. The firmware turns on the XIAO's pull-up on D3, so
 *     a carrier without a pull-up on INT works too.
 *   - LPn is driven by the firmware, so a pull-up on it is not needed.
 *   - INT and LPn are both optional: see TOF_INT_PIN and TOF_LPN_PIN.
 *
 * The connections and a first power-up procedure are in README.md.
 */

#ifndef LTP_TOF_SOURCE_CONFIG_H
#define LTP_TOF_SOURCE_CONFIG_H

#include <Arduino.h>

// ============================================================================
// SENSOR WIRING
// ============================================================================

// The board's default I2C pins: D4 (GPIO22) and D5 (GPIO23) on the XIAO.
#ifndef TOF_SDA_PIN
#define TOF_SDA_PIN             SDA
#endif
#ifndef TOF_SCL_PIN
#define TOF_SCL_PIN             SCL
#endif

// The sensor pulls INT low for a moment when a frame is ready. Build with
// -DTOF_INT_PIN=-1 if the wire is left out: the sensor is then asked over
// I2C every TOF_POLL_MS whether it has a frame.
#ifndef TOF_INT_PIN
#define TOF_INT_PIN             D3
#endif

// LPn low switches the sensor's I2C interface off. The firmware holds it
// high. Build with -DTOF_LPN_PIN=-1 if the wire is left out and the carrier
// pulls LPn up by itself.
#ifndef TOF_LPN_PIN
#define TOF_LPN_PIN             D2
#endif

// 7-bit I2C address (0x52 as an 8-bit write address in ST's documents).
#define TOF_I2C_ADDRESS         0x29

// 400 kHz works with any pull-up a carrier is likely to have. The sensor
// accepts 1 MHz, which would shorten each read; not tried here.
#ifndef TOF_I2C_HZ
#define TOF_I2C_HZ              400000
#endif

// Largest I2C transfer the driver may ask for, once the sensor is running.
// The ESP32 core's Wire buffer is set to twice this so that a write of this
// many bytes plus its two address bytes always fits.
#define TOF_I2C_PACKET_BYTES    128
#define TOF_WIRE_BUFFER_BYTES   (2 * TOF_I2C_PACKET_BYTES)

// How long LPn is held each way when the I2C interface is restarted.
#define TOF_LPN_PULSE_MS        10

// ============================================================================
// SENSOR TIMING
// ============================================================================

// Fastest ranging the sensor does at each resolution (ST's figures).
#define TOF_MAX_RATE_8X8_HZ     15
#define TOF_MAX_RATE_4X4_HZ     60

// With no INT wire, or when INT has stayed quiet for TOF_INT_GRACE_PERIODS
// frame times, the sensor is polled this often for a ready frame.
#define TOF_POLL_MS             5
#define TOF_INT_GRACE_PERIODS   2

// No frame for this long while ranging means the sensor has stopped: it is
// then restarted. Several frame times at the slowest rate (1 Hz).
#define TOF_STALL_MS            4000

// How often to look for a sensor that did not answer, and how long to wait
// after a start that failed before trying again.
#define TOF_PROBE_MS            2000
#define TOF_RETRY_MS            5000

// The sensor driver can wait for the sensor for ever (see tof_sensor.h). If
// loop() has not come round for this long the board restarts. A start of the
// sensor, the longest thing loop() does, takes a few seconds.
#define LOOP_WATCHDOG_S         30

// After a restart by that watchdog the sensor is left alone for this long,
// so that the device answers on the network and its console, and says so,
// before it tries what stopped it again.
#define TOF_AFTER_WATCHDOG_MS   60000

// ============================================================================
// ANTENNA
// ============================================================================

// The XIAO ESP32-C6 has a ceramic antenna on the board and a U.FL socket.
// The core selects the ceramic antenna at start-up. Build with
// -DUSE_EXTERNAL_ANTENNA=1 to switch to the socket (GPIO14 high).
#ifndef USE_EXTERNAL_ANTENNA
#define USE_EXTERNAL_ANTENNA    0
#endif

// ============================================================================
// STATUS LED
// ============================================================================

// The XIAO's user LED. It lights when the pin is low (Seeed's documentation;
// if yours is the other way round, swap these two). -DSTATUS_LED_PIN=-1
// leaves the pin alone.
#ifndef STATUS_LED_PIN
#define STATUS_LED_PIN          LED_BUILTIN
#endif
#define STATUS_LED_ON           LOW
#define STATUS_LED_OFF          HIGH

// Blink periods: no WiFi, WiFi but no sensor frames. Steady on = both good.
#define LED_NO_WIFI_MS          1000
#define LED_NO_SENSOR_MS        200

// ============================================================================
// NETWORK
// ============================================================================

#define WIFI_CONNECT_TIMEOUT    30000   // ms
#define WIFI_RECONNECT_DELAY    5000    // ms between retries
#define TCP_SERVER_PORT         5000    // LTP control channel

// The source side of LTP as ltp_source/source.py speaks it. Sources take no
// part in the device-auth claim protocol that later versions added for sinks.
#define PROTOCOL_VERSION        "0.1"

// Control connections held open at once. The controller keeps one open per
// route for as long as the route runs, and opens short ones to read or set
// controls and to check the device is alive.
#define MAX_TCP_CLIENTS         8

// Longest control message accepted. A subscribe request is about 150 bytes.
#define CLIENT_LINE_BUFFER_SIZE 1024

// Largest reply: the capability response, which lists every control.
#define REPLY_BUFFER_SIZE       6144

// Subscribers streamed to at once.
#define MAX_STREAMS             6

// A peer that vanished without closing its connection (power cut, cable
// pulled) is found by TCP keep-alive probes: the first after KEEPALIVE_IDLE_S
// of silence, then every KEEPALIVE_INTERVAL_S, and the connection is closed
// after KEEPALIVE_COUNT unanswered. Its streams stop with it.
#define KEEPALIVE_IDLE_S        10
#define KEEPALIVE_INTERVAL_S    5
#define KEEPALIVE_COUNT         3

// ============================================================================
// DEVICE
// ============================================================================

#define FIRMWARE_VERSION_MAJOR  1
#define FIRMWARE_VERSION_MINOR  0
#define FIRMWARE_VERSION_TEXT   "1.0"
#define FIRMWARE_NAME           "ltp-tof-source"
#define DEVICE_NAME_DEFAULT     "VL53L5CX ToF"
#define DEVICE_NAME_MAXLEN      31
#define DEVICE_DESCRIPTION      "VL53L5CX 8x8 time-of-flight distance sensor"

#define NVS_NAMESPACE           "ltp_tof"

#define SERIAL_BAUD             115200
#define TERMINAL_LINE_MAX       128

// Settings changed over the network are written to flash once they have
// stayed unchanged this long, so a slider being dragged costs one write.
#define SETTINGS_SAVE_DELAY_MS  3000

// Time to let the reply to a reboot request leave before restarting.
#define REBOOT_DELAY_MS         200

struct DeviceConfig {
    char wifiSsid[33];
    char wifiPassword[65];
};

#endif // LTP_TOF_SOURCE_CONFIG_H
