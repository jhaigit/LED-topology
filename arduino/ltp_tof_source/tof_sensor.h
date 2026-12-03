/**
 * LTP ToF Source - the VL53L5CX
 *
 * Finds the sensor, starts it, keeps it ranging with the wanted settings and
 * hands over each frame as a TofZones. Uses SparkFun's VL53L5CX library,
 * which wraps ST's driver.
 *
 * What to know about that library and the sensor:
 *
 *   - Starting the sensor means sending it its firmware, about 84 KB, over
 *     I2C, 32 bytes to a transfer. begin() does not return until that is
 *     done: several seconds at 400 kHz, during which the control channel
 *     does not answer. It happens at power-up and whenever the sensor has to
 *     be started again.
 *   - begin() allocates the driver's state and keeps it when it fails. The
 *     state is released here before each new attempt, and begin() is only
 *     called once the sensor has acknowledged its address, so that a sensor
 *     that is not connected costs no memory however long it stays away.
 *   - Resolution, rate, sharpener and target order are changed with ranging
 *     stopped.
 *   - The driver waits for the sensor in loops that have no way out: its
 *     2 s and 5 s "timeouts" set an error and go on waiting. A sensor that
 *     acknowledges its address but never gives the awaited answer, or a wire
 *     that comes off part-way through a start, holds the caller for good.
 *     Nothing here can prevent that, so the sketch runs the loop under a
 *     watchdog (LOOP_WATCHDOG_S) that restarts the board, and after such a
 *     restart the sensor is left alone for TOF_AFTER_WATCHDOG_MS so that the
 *     device can be reached and says what happened. For the same reason the
 *     sensor is only told to stop ranging when it was set ranging, and a
 *     sensor that stalls is started from scratch.
 *   - A zone counts as valid when the sensor detected a target in it and
 *     gave it status 5 or 9, the two ST calls fully valid.
 *   - The sensor pulls INT low for a moment as each frame becomes ready.
 *     The interrupt only sets a flag; the frame is read from loop(). If INT
 *     stays quiet (wire off, or left out) the sensor is asked every
 *     TOF_POLL_MS instead, so the source works without it, at the same rate,
 *     and `info` shows which way frames came.
 */

#ifndef TOF_SENSOR_H
#define TOF_SENSOR_H

#include <Arduino.h>
#include <Wire.h>
#include <SparkFun_VL53L5CX_Library.h>
#include "config.h"
#include "console.h"
#include "tof_settings.h"

// Target statuses that ST's guide (UM2884) rates as fully valid.
#define TOF_STATUS_VALID            5
#define TOF_STATUS_VALID_LARGE_PULSE 9

#define TOF_STATUS_TEXT_SIZE        64
#define TOF_RATE_WINDOW_MS          1000

enum class TofSensorState : uint8_t {
    ABSENT,         // no answer at the sensor's address
    FAILED,         // answered, but would not start
    RANGING
};

class TofSensor {
public:
    // Counters for `info`.
    uint32_t frames = 0;
    uint32_t framesByInterrupt = 0;     // found through INT
    uint32_t framesByPoll = 0;          // found by asking
    uint32_t readErrors = 0;
    uint32_t stalls = 0;
    uint32_t starts = 0;
    uint16_t measuredHz = 0;

    // `holdOffMs`: how long to leave the sensor alone before the first
    // attempt to start it.
    void begin(const TofSettings& settings, uint32_t holdOffMs = 0) {
        wanted = settings;
        if (lpnPin >= 0) pinMode(lpnPin, OUTPUT);
        restartInterface();
        if (intPin >= 0) {
            pinMode(intPin, INPUT_PULLUP);
            attachInterrupt(digitalPinToInterrupt(intPin), onFrameReady, FALLING);
        }
        Wire.setBufferSize(TOF_WIRE_BUFFER_BYTES);
        Wire.begin(TOF_SDA_PIN, TOF_SCL_PIN, TOF_I2C_HZ);
        setStatus(holdOffMs ? "left alone for a while: the watchdog restarted the board"
                            : "not started");
        nextAttemptMs = millis() + holdOffMs;
    }

    // New settings: put into effect on the next pass through update().
    void configure(const TofSettings& settings) {
        wanted = settings;
        applyPending = true;
    }

    // Call from loop(). True when `zones` has been filled with a new frame.
    bool update(uint32_t now, TofZones& zones) {
        if (state != TofSensorState::RANGING) {
            if ((int32_t)(now - nextAttemptMs) < 0) return false;
            if (!probe()) {
                if (!reportedAbsent) {
                    console.printf("Sensor: no answer at I2C address 0x%02X\r\n", TOF_I2C_ADDRESS);
                    reportedAbsent = true;
                }
                state = TofSensorState::ABSENT;
                setStatus("not found");
                nextAttemptMs = now + TOF_PROBE_MS;
                return false;
            }
            reportedAbsent = false;
            start();
            return false;
        }

        if (applyPending) {
            applyPending = false;
            apply();
            // That took time and `now` is from before it: look for frames on
            // the next pass.
            return false;
        }

        updateRate(now);

        bool byInterrupt = false;
        bool look = false;
        if (frameReadyFlag) {
            frameReadyFlag = false;
            byInterrupt = true;
            look = true;
        } else if (now - lastPollMs >= TOF_POLL_MS) {
            // While INT is doing its work, ask only when a frame is overdue.
            // Once a frame had to be found by asking, keep asking, or every
            // frame would be found that late.
            uint32_t grace = interruptWorks ? TOF_INT_GRACE_PERIODS * (1000u / appliedRateHz) : 0;
            look = now - lastFrameMs >= grace;
        }
        if (look) {
            lastPollMs = now;
            if (driver.isDataReady()) {
                interruptWorks = byInterrupt;
                return read(now, byInterrupt, zones);
            }
        }

        if (now - lastFrameMs >= TOF_STALL_MS) recover();
        return false;
    }

    TofSensorState getState() const { return state; }
    bool isRanging() const { return state == TofSensorState::RANGING; }
    const char* statusText() const { return status; }
    uint32_t lastFrameAt() const { return lastFrameMs; }
    bool hasInterruptPin() const { return intPin >= 0; }

private:
    SparkFun_VL53L5CX driver;
    VL53L5CX_ResultsData results;
    TofSettings wanted;
    TofSensorState state = TofSensorState::ABSENT;
    char status[TOF_STATUS_TEXT_SIZE] = "";

    const int intPin = TOF_INT_PIN;
    const int lpnPin = TOF_LPN_PIN;

    bool driverAllocated = false;
    bool rangingStarted = false;        // the sensor was told to range
    bool interruptWorks = false;        // the last frame was announced on INT
    bool applyPending = false;
    bool reportedAbsent = false;
    uint8_t appliedSide = TOF_SIDE_8X8;
    uint8_t appliedRateHz = 1;
    uint32_t nextAttemptMs = 0;         // when to look for the sensor again
    uint32_t lastFrameMs = 0;
    uint32_t lastPollMs = 0;
    uint32_t rateWindowStartMs = 0;
    uint16_t rateWindowFrames = 0;

    static volatile bool frameReadyFlag;

    static void IRAM_ATTR onFrameReady() { frameReadyFlag = true; }

    void setStatus(const char* text) {
        strncpy(status, text, sizeof(status) - 1);
        status[sizeof(status) - 1] = '\0';
        tofSensorStatusText = status;
    }

    // Switch the sensor's I2C interface off and on again with LPn. This does
    // not reset the sensor; it clears an interface left half-way through a
    // transfer, for instance by a reset of this board.
    void restartInterface() {
        if (lpnPin < 0) return;
        digitalWrite(lpnPin, LOW);
        delay(TOF_LPN_PULSE_MS);
        digitalWrite(lpnPin, HIGH);
        delay(TOF_LPN_PULSE_MS);
    }

    bool probe() {
        Wire.beginTransmission((uint8_t)TOF_I2C_ADDRESS);
        return Wire.endTransmission() == 0;
    }

    void fail(const char* what) {
        snprintf(status, sizeof(status), "%s (driver error %u, sensor says %lu)", what,
                 (unsigned)driver.lastError.lastErrorCode,
                 (unsigned long)driver.lastError.lastErrorValue);
        tofSensorStatusText = status;
        console.printf("Sensor: %s\r\n", status);
        state = TofSensorState::FAILED;
        nextAttemptMs = millis() + TOF_RETRY_MS;
    }

    // Free what the library's begin() allocated: it would allocate again.
    void releaseDriver() {
        if (!driverAllocated) return;
        delete driver.VL53L5CX_i2c;
        delete driver.Dev;
        driver.VL53L5CX_i2c = nullptr;
        driver.Dev = nullptr;
        driverAllocated = false;
    }

    void start() {
        console.println("Sensor: found, sending it its firmware (takes a few seconds)...");
        setStatus("starting");
        uint32_t startedAt = millis();
        releaseDriver();
        driverAllocated = true;
        rangingStarted = false;
        starts++;
        if (!driver.begin((uint8_t)TOF_I2C_ADDRESS, Wire)) {
            fail("did not start");
            return;
        }
        // Larger transfers from here on: a frame is read in fewer pieces.
        driver.setWireMaxPacketSize(TOF_I2C_PACKET_BYTES);
        console.printf("Sensor: started in %lu ms\r\n", (unsigned long)(millis() - startedAt));
        applyPending = false;
        apply();
    }

    // Put the wanted settings into the sensor and set it ranging.
    bool apply() {
        if (rangingStarted) {
            rangingStarted = false;
            if (!driver.stopRanging()) { fail("would not stop ranging"); return false; }
        }
        uint8_t side = wanted.zonesPerSide;
        uint8_t rate = wanted.rateHz;
        // Resolution first: it decides which rates the sensor accepts.
        if (!driver.setResolution((uint8_t)(side * side))) { fail("resolution refused"); return false; }
        if (!driver.setRangingFrequency(rate)) { fail("rate refused"); return false; }
        if (!driver.setSharpenerPercent(wanted.sharpenerPct)) { fail("sharpener refused"); return false; }
        if (!driver.setTargetOrder(wanted.targetOrder == TOF_ORDER_CLOSEST
                                   ? SF_VL53L5CX_TARGET_ORDER::CLOSEST
                                   : SF_VL53L5CX_TARGET_ORDER::STRONGEST)) {
            fail("target order refused");
            return false;
        }
        if (!driver.startRanging()) { fail("ranging did not start"); return false; }
        rangingStarted = true;

        appliedSide = side;
        appliedRateHz = rate;
        frameReadyFlag = false;
        interruptWorks = intPin >= 0;       // until a frame shows otherwise
        uint32_t now = millis();
        lastFrameMs = now;          // the stall clock starts here
        lastPollMs = now;
        rateWindowStartMs = now;
        rateWindowFrames = 0;
        state = TofSensorState::RANGING;
        snprintf(status, sizeof(status), "ranging %ux%u at %u Hz",
                 (unsigned)side, (unsigned)side, (unsigned)rate);
        tofSensorStatusText = status;
        console.printf("Sensor: %s\r\n", status);
        return true;
    }

    bool read(uint32_t now, bool byInterrupt, TofZones& zones) {
        if (!driver.getRangingData(&results)) {
            readErrors++;
            return false;
        }
        zones.side = appliedSide;
        uint8_t count = (uint8_t)(appliedSide * appliedSide);
        for (uint8_t i = 0; i < count; i++) {
            // Each zone's first target; the rest, if the driver is built
            // for more than one a zone, are not used.
            uint16_t target = (uint16_t)i * VL53L5CX_NB_TARGET_PER_ZONE;
            uint8_t targetStatus = results.target_status[target];
            zones.mm[i] = results.distance_mm[target];
            zones.valid[i] = results.nb_target_detected[i] > 0
                             && (targetStatus == TOF_STATUS_VALID
                                 || targetStatus == TOF_STATUS_VALID_LARGE_PULSE);
        }
        frames++;
        if (byInterrupt) framesByInterrupt++; else framesByPoll++;
        rateWindowFrames++;
        lastFrameMs = now;
        return true;
    }

    void updateRate(uint32_t now) {
        uint32_t elapsed = now - rateWindowStartMs;
        if (elapsed < TOF_RATE_WINDOW_MS) return;
        measuredHz = (uint16_t)(((uint32_t)rateWindowFrames * 1000 + elapsed / 2) / elapsed);
        rateWindowStartMs = now;
        rateWindowFrames = 0;
    }

    // No frame for TOF_STALL_MS: start the sensor from scratch if it is still
    // there. Its start resets it, which telling it to stop might not survive.
    void recover() {
        stalls++;
        measuredHz = 0;
        if (!probe()) {
            console.println("Sensor: stopped answering");
            state = TofSensorState::ABSENT;
            reportedAbsent = true;
            setStatus("stopped answering");
            nextAttemptMs = millis() + TOF_PROBE_MS;
            return;
        }
        console.println("Sensor: no frames, starting it again");
        restartInterface();
        start();
    }
};

volatile bool TofSensor::frameReadyFlag = false;

#endif // TOF_SENSOR_H
