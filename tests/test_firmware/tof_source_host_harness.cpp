// Run the ltp_tof_source sketch on the host.
//
// The sketch is compiled as it is, against the stand-ins in tof_host/: the
// Arduino core, WiFi as loopback sockets, NVS as a file, the task watchdog,
// and SparkFun's VL53L5CX library as a made-up sensor that ranges a scene the
// test sets. The made-up sensor behaves as the real one does where the
// firmware could get it wrong: after a start it is at 4 x 4 and 1 Hz, it
// takes settings only while it is not ranging, it refuses a rate its
// resolution cannot do, it announces each frame once, on INT and to whoever
// asks, and every call on it takes time.
//
// Time is the firmware's own: the clock moves only when the firmware waits
// (delay(), or a call on the sensor), by exactly that much, so what the
// firmware sees does not depend on how busy the host is. Real time is made to
// keep pace: a wait of t takes t / speed of real time, so that a test can
// talk to the firmware while it runs.
//
//   stdin    one line at a time. A line that starts with '!' is for the
//            harness (below); any other line is typed at the firmware's USB
//            console.
//   stdout   what the firmware prints on its USB console, and among it
//            "HOST: ..." lines: what the firmware did to its hardware, and
//            "HOST: ok <command>" once a harness command has been carried
//            out. One stream, so that the order of the two is kept. Each
//            HOST line is wrapped in the control characters RS (0x1E) and US
//            (0x1F), by which a reader takes it out of the console's text.
//   stderr   nothing, unless a sanitizer has something to report.
//
// Harness commands:
//   !speed <x>                 the firmware's time runs x times as fast as real time
//   !now                       log the firmware's clock, in ms
//   !sync <n>                  nothing: its "ok" tells a reader it has seen
//                              everything the firmware did before it
//   !scene flat <mm>           every zone a valid target at <mm>
//   !scene ramp                zone i at 100 + 50 i mm: no two zones alike
//   !scene empty               no target in any zone
//   !zone <i> <mm> <status> <targets>   one zone, as the sensor would report it
//   !sensor absent | present   whether anything answers at the I2C address
//   !sensor failbegin <n>      the next n starts fail
//   !sensor failread <n>       the next n frame reads fail
//   !sensor stall              no more frames until the sensor is started again
//   !sensor hang               the next start never returns
//   !sensor startms <ms>       how long a start takes
//   !int on | off              whether the INT wire is connected
//   !wifi up | down
//   !closed early | late       whether a connection the peer has closed counts as
//                              closed while it still holds unread data (WiFi.h)
//   !led                       log the status LED's level, how often it has changed,
//                              and the firmware's clock
//   !allocs                    log how many driver objects exist
//   !quit
//
// Environment:
//   TOF_HOST_NVS            file that stands in for the flash settings store
//   TOF_HOST_TCP_PORT       port for the control channel (default: any free one)
//   TOF_HOST_RESET_REASON   what the firmware is told restarted it: "wdt", "sw",
//                           "int_wdt", "rtc_wdt", "unknown" (default: power-on)
//   TOF_HOST_CLOCK_START    what millis() starts at (default 0)
//   TOF_HOST_START          harness commands to carry out before the firmware
//                           starts, without the '!', separated by ';'

#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdarg.h>
#include <time.h>
#include <unistd.h>

#include <deque>
#include <string>

#include "Arduino.h"
#include "ESPmDNS.h"
#include "SparkFun_VL53L5CX_Library.h"
#include "WiFi.h"
#include "Wire.h"
#include "esp_task_wdt.h"

#include "config.h"         // the sketch's: pins, so the harness knows which is which

HostSerial Serial;
EspClass ESP;
TwoWire Wire;
WiFiClass WiFi;
MDNSResponder MDNS;
bool hostWifiUp = true;
bool hostClosedShowsEarly = false;

// build_info.cpp of a real build.
const char* GIT_COMMIT = "hostrun";
const char* BUILD_DATE = "20261203";

// ----------------------------------------------------------------------------
// Log and clock
// ----------------------------------------------------------------------------

#define LOG_OPENS  '\x1e'
#define LOG_CLOSES '\x1f'

void hostLog(const char* format, ...) {
    char line[600];
    int at = snprintf(line, sizeof(line), "%cHOST: ", LOG_OPENS);
    va_list args;
    va_start(args, format);
    int length = vsnprintf(line + at, sizeof(line) - (size_t)at - 2, format, args);
    va_end(args);
    if (length < 0) return;
    at += length;
    if (at > (int)sizeof(line) - 3) at = (int)sizeof(line) - 3;
    line[at++] = LOG_CLOSES;
    line[at++] = '\n';
    hostSerialWrite((const uint8_t*)line, (size_t)at);
}

static uint64_t realMicros() {
    timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000u + (uint64_t)t.tv_nsec / 1000u;
}

// The firmware's clock: milliseconds since power-up, plus where it started.
static double simNow = 0.0;

// Pacing: real time is held to simulated time from this point on.
static double timeScale = 1.0;
static double paceFromSim = 0.0;
static uint64_t paceFromRealUs = 0;

static void paceFromHere() {
    paceFromSim = simNow;
    paceFromRealUs = realMicros();
}

static void setTimeScale(double scale) {
    timeScale = scale;
    paceFromHere();
}

// The last stretch of a wait is spent watching the clock, not asleep: a
// sleep comes back late, in a virtual machine by milliseconds (measured here:
// 3.7 ms for one of 20 us), and the firmware's time would run that much
// slower than asked. It costs a processor while a board runs.
#define WATCH_CLOCK_BELOW_US    5000.0
#define LONGEST_SLEEP_US        2000.0

// If real time has got this far ahead (the host was busy elsewhere), the
// firmware is not hurried along to make it up.
#define PACE_FORGIVEN_US        5000.0

// Wait until real time has caught up with the firmware's clock.
static void keepPace() {
    double dueUs = (simNow - paceFromSim) / timeScale * 1000.0;
    for (;;) {
        double early = dueUs - (double)(realMicros() - paceFromRealUs);
        if (early <= 0.0) {
            if (-early > PACE_FORGIVEN_US) paceFromHere();
            return;
        }
        double sleepUs = early - WATCH_CLOCK_BELOW_US;
        if (sleepUs > LONGEST_SLEEP_US) sleepUs = LONGEST_SLEEP_US;
        if (sleepUs >= 1.0) usleep((useconds_t)sleepUs);
    }
}

uint32_t hostMillis() { return (uint32_t)(uint64_t)simNow; }

// ----------------------------------------------------------------------------
// Watchdog
// ----------------------------------------------------------------------------

static bool watchdogOn = false;
static double watchdogLimitMs = 0.0;
static double watchdogFedAt = 0.0;

#define EXIT_WATCHDOG 3
#define EXIT_RESTART  4

esp_err_t esp_task_wdt_reconfigure(const esp_task_wdt_config_t* config) {
    watchdogLimitMs = config->timeout_ms;
    hostLog("watchdog limit %u ms panic=%d", (unsigned)config->timeout_ms, (int)config->trigger_panic);
    return ESP_OK;
}

esp_err_t esp_task_wdt_init(const esp_task_wdt_config_t* config) {
    return esp_task_wdt_reconfigure(config);
}

void enableLoopWDT() {
    watchdogOn = true;
    watchdogFedAt = simNow;
    hostLog("watchdog on");
}

static void watchdogCheck() {
    if (!watchdogOn || watchdogLimitMs <= 0.0) return;
    if (simNow - watchdogFedAt < watchdogLimitMs) return;
    hostLog("watchdog fired");
    _exit(EXIT_WATCHDOG);
}

// ----------------------------------------------------------------------------
// The made-up sensor
// ----------------------------------------------------------------------------

#define SENSOR_ZONES            64
#define SENSOR_DEFAULT_ZONES    16      // 4 x 4: what a real one is at after its start
#define SENSOR_DEFAULT_HZ       1
#define SENSOR_STATUS_VALID     5
#define SENSOR_STATUS_NO_TARGET 255

// Simulated time each driver call takes: the I2C traffic of the real thing.
#define COST_SETTING_MS         2.0
#define COST_ASK_MS             0.3
#define COST_READ_MS            7.0

// What a zone outside the current resolution holds: something the firmware
// must not let into the picture.
#define SENSOR_STALE_MM         9999

struct MadeUpSensor {
    bool present = true;
    bool intWired = true;
    bool lpnHigh = TOF_LPN_PIN < 0;     // not driven: the carrier's pull-up holds it
    bool started = false;
    bool ranging = false;
    bool stalled = false;
    bool hangNextStart = false;
    int failStarts = 0;
    int failReads = 0;
    double startMs = 50.0;
    uint8_t zones = SENSOR_DEFAULT_ZONES;
    uint8_t rateHz = SENSOR_DEFAULT_HZ;
    double nextFrameAt = 0.0;
    bool announce = false;              // a frame nobody has been told of yet
    int16_t mm[SENSOR_ZONES];
    uint8_t status[SENSOR_ZONES];
    uint8_t targets[SENSOR_ZONES];
};

static MadeUpSensor sensorModel;
static void (*frameInterrupt)() = nullptr;
static int driverObjects = 0;

static void sceneFlat(int mm) {
    for (int i = 0; i < SENSOR_ZONES; i++) {
        sensorModel.mm[i] = (int16_t)mm;
        sensorModel.status[i] = SENSOR_STATUS_VALID;
        sensorModel.targets[i] = 1;
    }
}

static void sceneRamp() {
    for (int i = 0; i < SENSOR_ZONES; i++) {
        sensorModel.mm[i] = (int16_t)(100 + 50 * i);
        sensorModel.status[i] = SENSOR_STATUS_VALID;
        sensorModel.targets[i] = 1;
    }
}

static void sceneEmpty() {
    for (int i = 0; i < SENSOR_ZONES; i++) {
        sensorModel.mm[i] = 0;
        sensorModel.status[i] = SENSOR_STATUS_NO_TARGET;
        sensorModel.targets[i] = 0;
    }
}

static bool sensorProducing() {
    const MadeUpSensor& s = sensorModel;
    return s.ranging && !s.stalled && s.present;
}

// A frame that has become due is announced, on INT if the wire is there.
static void sensorAdvance() {
    MadeUpSensor& s = sensorModel;
    if (!sensorProducing() || simNow < s.nextFrameAt) return;
    double period = 1000.0 / s.rateHz;
    while (s.nextFrameAt <= simNow) s.nextFrameAt += period;    // unread frames are overwritten
    s.announce = true;
    if (s.intWired && frameInterrupt) frameInterrupt();
}

// Let the firmware's time pass: the clock moves on by `ms`, stopping at each
// frame the sensor produces on the way, and real time follows.
static void simSleep(double ms) {
    double until = simNow + ms;
    for (;;) {
        bool frameFirst = sensorProducing() && sensorModel.nextFrameAt <= until;
        double next = frameFirst ? sensorModel.nextFrameAt : until;
        if (next > simNow) simNow = next;
        sensorAdvance();
        watchdogCheck();
        if (simNow >= until) break;
    }
    keepPace();
}

void hostDelay(uint32_t ms) { simSleep(ms); }

bool hostI2cAcks(uint8_t address) {
    return sensorModel.present && sensorModel.lpnHigh && address == TOF_I2C_ADDRESS;
}

SparkFun_VL53L5CX_IO::SparkFun_VL53L5CX_IO() { driverObjects++; }
SparkFun_VL53L5CX_IO::~SparkFun_VL53L5CX_IO() { driverObjects--; }
VL53L5CX_Configuration::VL53L5CX_Configuration() { driverObjects++; }
VL53L5CX_Configuration::~VL53L5CX_Configuration() { driverObjects--; }

static bool refuse(SparkFun_VL53L5CX& driver, uint32_t value) {
    driver.lastError.lastErrorCode = SF_VL53L5CX_ERROR_TYPE::DEVICE_INITIALIZATION_ERROR;
    driver.lastError.lastErrorValue = value;
    return false;
}

// Like the real one: allocates on every call, and keeps what it allocated.
bool SparkFun_VL53L5CX::begin(uint8_t address, TwoWire&) {
    MadeUpSensor& s = sensorModel;
    VL53L5CX_i2c = new SparkFun_VL53L5CX_IO();
    Dev = new VL53L5CX_Configuration();
    hostLog("sensor begin 0x%02x", address);
    if (!hostI2cAcks(address)) return refuse(*this, 1);
    if (s.hangNextStart) {
        hostLog("sensor hangs");
        for (;;) simSleep(10.0);
    }
    // The start resets the sensor, whatever state it was in.
    s.started = false;
    s.ranging = false;
    s.stalled = false;
    s.announce = false;
    simSleep(s.startMs);
    if (s.failStarts > 0) {
        s.failStarts--;
        return refuse(*this, 66);
    }
    s.started = true;
    s.zones = SENSOR_DEFAULT_ZONES;
    s.rateHz = SENSOR_DEFAULT_HZ;
    return true;
}

void SparkFun_VL53L5CX::setWireMaxPacketSize(uint8_t size) {
    hostLog("sensor packet %u", (unsigned)size);
}

// Settings are taken by a started sensor that is not ranging.
static bool takesSettings(SparkFun_VL53L5CX& driver, const char* what) {
    simSleep(COST_SETTING_MS);
    const MadeUpSensor& s = sensorModel;
    if (s.present && s.lpnHigh && s.started && !s.ranging) return true;
    hostLog("sensor refuses %s: %s", what, s.ranging ? "ranging" : "not started");
    return refuse(driver, 2);
}

static uint8_t maxRateFor(uint8_t zones) {
    return zones == SENSOR_ZONES ? TOF_MAX_RATE_8X8_HZ : TOF_MAX_RATE_4X4_HZ;
}

bool SparkFun_VL53L5CX::setResolution(uint8_t resolution) {
    if (!takesSettings(*this, "resolution")) return false;
    if (resolution != SENSOR_ZONES && resolution != SENSOR_DEFAULT_ZONES) return refuse(*this, 127);
    sensorModel.zones = resolution;
    hostLog("sensor resolution %u", (unsigned)resolution);
    return true;
}

bool SparkFun_VL53L5CX::setRangingFrequency(uint8_t hz) {
    if (!takesSettings(*this, "rate")) return false;
    if (hz < 1 || hz > maxRateFor(sensorModel.zones)) {
        hostLog("sensor refuses rate %u at %u zones", (unsigned)hz, (unsigned)sensorModel.zones);
        return refuse(*this, 127);
    }
    sensorModel.rateHz = hz;
    hostLog("sensor rate %u", (unsigned)hz);
    return true;
}

bool SparkFun_VL53L5CX::setSharpenerPercent(uint8_t percent) {
    if (!takesSettings(*this, "sharpener")) return false;
    if (percent > 99) return refuse(*this, 127);
    hostLog("sensor sharpener %u", (unsigned)percent);
    return true;
}

bool SparkFun_VL53L5CX::setTargetOrder(SF_VL53L5CX_TARGET_ORDER order) {
    if (!takesSettings(*this, "target order")) return false;
    hostLog("sensor order %s", order == SF_VL53L5CX_TARGET_ORDER::CLOSEST ? "closest" : "strongest");
    return true;
}

bool SparkFun_VL53L5CX::startRanging() {
    MadeUpSensor& s = sensorModel;
    if (!takesSettings(*this, "start")) return false;
    if (s.rateHz > maxRateFor(s.zones)) return refuse(*this, 127);
    s.ranging = true;
    s.announce = false;
    s.nextFrameAt = simNow + 1000.0 / s.rateHz;
    hostLog("sensor start %u zones %u Hz", (unsigned)s.zones, (unsigned)s.rateHz);
    return true;
}

bool SparkFun_VL53L5CX::stopRanging() {
    MadeUpSensor& s = sensorModel;
    simSleep(COST_SETTING_MS);
    // The firmware is to stop only a sensor it set ranging: on the real
    // driver a stop that is not answered never returns.
    if (!s.present || !s.started || !s.ranging) {
        hostLog("sensor stop refused: not ranging");
        return refuse(*this, 3);
    }
    s.ranging = false;
    hostLog("sensor stop");
    return true;
}

// True once per frame, as the real driver's check is.
bool SparkFun_VL53L5CX::isDataReady() {
    MadeUpSensor& s = sensorModel;
    simSleep(COST_ASK_MS);
    if (!s.present || !s.ranging || !s.announce) return false;
    s.announce = false;
    return true;
}

bool SparkFun_VL53L5CX::getRangingData(VL53L5CX_ResultsData* results) {
    MadeUpSensor& s = sensorModel;
    simSleep(COST_READ_MS);
    if (!s.present || !s.ranging) return refuse(*this, 4);
    if (s.failReads > 0) {
        s.failReads--;
        return refuse(*this, 5);
    }
    for (int i = 0; i < SENSOR_ZONES; i++) {
        bool inUse = i < s.zones;
        results->distance_mm[i] = inUse ? s.mm[i] : (int16_t)SENSOR_STALE_MM;
        results->target_status[i] = inUse ? s.status[i] : (uint8_t)SENSOR_STATUS_VALID;
        results->nb_target_detected[i] = inUse ? s.targets[i] : (uint8_t)1;
    }
    return true;
}

// ----------------------------------------------------------------------------
// Pins, serial port, restart
// ----------------------------------------------------------------------------

static int ledLevel = -1;
static unsigned ledChanges = 0;

void hostPinMode(int pin, int mode) { hostLog("pinmode %d %d", pin, mode); }

void hostPinWrite(int pin, int level) {
    static const int ledPin = STATUS_LED_PIN;
    static const int lpnPin = TOF_LPN_PIN;
    if (pin == ledPin) {
        if (level != ledLevel) ledChanges++;
        ledLevel = level;
        return;
    }
    if (pin == lpnPin) sensorModel.lpnHigh = level != 0;
    hostLog("pin %d %d", pin, level);
}

void hostAttachInterrupt(int pin, void (*isr)()) {
    hostLog("interrupt on pin %d", pin);
    frameInterrupt = isr;
}

static std::deque<char> typed;

int hostSerialAvailable() { return (int)typed.size(); }

int hostSerialRead() {
    if (typed.empty()) return -1;
    char c = typed.front();
    typed.pop_front();
    return (unsigned char)c;
}

void hostSerialWrite(const uint8_t* data, size_t length) {
    while (length > 0) {
        ssize_t written = write(STDOUT_FILENO, data, length);
        if (written <= 0) return;
        data += written;
        length -= (size_t)written;
    }
}

void hostRestart() {
    hostLog("restart");
    _exit(EXIT_RESTART);
}

// ----------------------------------------------------------------------------
// Harness commands
// ----------------------------------------------------------------------------

static void harnessCommand(const char* line) {
    MadeUpSensor& s = sensorModel;
    char word[32] = "";
    double number = 0.0;
    int a = 0, b = 0, c = 0, d = 0;

    if (sscanf(line, "speed %lf", &number) == 1 && number > 0.0) setTimeScale(number);
    else if (sscanf(line, "scene flat %d", &a) == 1) sceneFlat(a);
    else if (strcmp(line, "scene ramp") == 0) sceneRamp();
    else if (strcmp(line, "scene empty") == 0) sceneEmpty();
    else if (sscanf(line, "zone %d %d %d %d", &a, &b, &c, &d) == 4 && a >= 0 && a < SENSOR_ZONES) {
        s.mm[a] = (int16_t)b;
        s.status[a] = (uint8_t)c;
        s.targets[a] = (uint8_t)d;
    }
    else if (strcmp(line, "sensor absent") == 0) s.present = false;
    else if (strcmp(line, "sensor present") == 0) s.present = true;
    else if (sscanf(line, "sensor failbegin %d", &a) == 1) s.failStarts = a;
    else if (sscanf(line, "sensor failread %d", &a) == 1) s.failReads = a;
    else if (strcmp(line, "sensor stall") == 0) s.stalled = true;
    else if (strcmp(line, "sensor hang") == 0) s.hangNextStart = true;
    else if (sscanf(line, "sensor startms %lf", &number) == 1) s.startMs = number;
    else if (sscanf(line, "int %31s", word) == 1) s.intWired = strcmp(word, "on") == 0;
    else if (sscanf(line, "wifi %31s", word) == 1) hostWifiUp = strcmp(word, "up") == 0;
    else if (sscanf(line, "closed %31s", word) == 1) hostClosedShowsEarly = strcmp(word, "early") == 0;
    else if (strcmp(line, "led") == 0) {
        hostLog("led level=%d changes=%u at=%.0f", ledLevel, ledChanges, simNow);
    }
    else if (strcmp(line, "allocs") == 0) hostLog("allocs %d", driverObjects);
    else if (strcmp(line, "now") == 0) hostLog("now %.0f", simNow);
    else if (sscanf(line, "sync %d", &a) == 1) {}
    else if (strcmp(line, "quit") == 0) _exit(0);
    else {
        hostLog("unknown command %s", line);
        return;
    }
    hostLog("ok %s", line);
}

// Take what has arrived on stdin. The harness ends with its stdin: a test
// that dies does not leave it running.
static void pumpStdin() {
    static std::string pending;
    char chunk[512];
    for (;;) {
        ssize_t got = read(STDIN_FILENO, chunk, sizeof(chunk));
        if (got == 0) _exit(0);
        if (got < 0) break;         // nothing waiting
        pending.append(chunk, (size_t)got);
    }
    size_t end;
    while ((end = pending.find('\n')) != std::string::npos) {
        std::string line = pending.substr(0, end);
        pending.erase(0, end + 1);
        if (!line.empty() && line[0] == '!') {
            harnessCommand(line.c_str() + 1);
        } else {
            typed.insert(typed.end(), line.begin(), line.end());
            typed.push_back('\n');
        }
    }
}

// ----------------------------------------------------------------------------
// The sketch
// ----------------------------------------------------------------------------

#include "ltp_tof_source.ino"

int main() {
    signal(SIGPIPE, SIG_IGN);
    fcntl(STDIN_FILENO, F_SETFL, fcntl(STDIN_FILENO, F_GETFL) | O_NONBLOCK);

    const char* clockStart = getenv("TOF_HOST_CLOCK_START");
    if (clockStart) simNow = strtod(clockStart, nullptr);
    paceFromHere();
    sceneFlat(1000);
    if (const char* first = getenv("TOF_HOST_START")) {
        std::string commands(first);
        size_t from = 0;
        while (from <= commands.size()) {
            size_t to = commands.find(';', from);
            if (to == std::string::npos) to = commands.size();
            if (to > from) harnessCommand(commands.substr(from, to - from).c_str());
            from = to + 1;
        }
    }

    setup();
    hostLog("setup done");
    for (;;) {
        pumpStdin();
        watchdogFedAt = simNow;     // the core feeds it before every pass
        loop();
        sensorAdvance();
    }
}
