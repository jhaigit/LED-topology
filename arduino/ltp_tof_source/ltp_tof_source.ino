/**
 * LTP ToF Source - VL53L5CX distance image as an LTP source on WiFi
 *
 * A Seeed XIAO ESP32-C6 reads a VL53L5CX time-of-flight sensor (8 x 8 zones)
 * and sends every ranging frame to its subscribers as an 8 x 8 RGB image,
 * distance shown as colour. On the network it is an LTP source
 * (mDNS _ltp-source._tcp, JSON control channel on TCP, frames by UDP), which
 * a controller routes to sinks like any other source.
 *
 *   - Circuit, pins, limits:        config.h
 *   - Sensor:                       tof_sensor.h
 *   - Frame to image:               tof_image.h
 *   - Settings and controls:        tof_settings.h
 *   - Control channel:              source_protocol.h
 *   - Data packet:                  ltp_packet.h
 *   - WiFi, TCP, mDNS, UDP:         net_transport.h
 *
 * Set WiFi up over USB: `wifi <ssid> <password>`, then `reboot`.
 */

#include <Preferences.h>
#include <esp_random.h>
#include <esp_rom_sys.h>
#include <esp_system.h>
#include <esp_task_wdt.h>
#include "config.h"
#include "console.h"
#include "build_info.h"
#include "tof_image.h"
#include "tof_settings.h"
#include "ltp_packet.h"
#include "tof_sensor.h"
#include "net_transport.h"
#include "source_protocol.h"
#include "usb_terminal.h"

ConsolePrint console;

// ============================================================================
// STATE
// ============================================================================

DeviceConfig deviceConfig;
TofSettings settings;
Preferences preferences;

TofSensor sensor;
NetTransport net;
SourceProtocol protocol;
UsbTerminal terminal;

// Text of a UUID and its terminator.
#define DEVICE_ID_SIZE 37
static char deviceId[DEVICE_ID_SIZE];
static char hostName[HOST_NAME_SIZE];

static TofZones zones;                      // the last ranging frame
static bool haveZones = false;
static TofRangeTracker rangeTracker;
static TofLimits lastLimits;
static uint8_t pixels[TOF_OUT_PIXELS][LTP_BYTES_PER_RGB_PIXEL];
static uint8_t packet[LTP_RGB_PACKET_SIZE(TOF_OUT_PIXELS)];
static char reply[REPLY_BUFFER_SIZE];

static uint32_t packetsSent = 0;
static uint32_t packetsFailed = 0;

static bool savePending = false;
static uint32_t saveDueMs = 0;
static bool advertised = false;
static esp_reset_reason_t resetReason = ESP_RST_UNKNOWN;
// The chip's own code for the last restart (soc/reset_reasons.h). The core
// folds several of these into one reason, and some into none: shown beside
// the reason so that a restart nobody saw can still be told apart afterwards.
static int resetChipCode = 0;

// Control messages answered in one pass through loop(), so that a talkative
// connection cannot hold the sensor up.
#define MESSAGES_PER_LOOP   4

// The loop rests this long each pass: frames arrive at most every 16 ms, and
// the WiFi stack gets the processor meanwhile.
#define LOOP_IDLE_MS        1

// ============================================================================
// SETTINGS STORAGE (NVS)
// ============================================================================

static void saveSettings() {
    settings.magic = TOF_SETTINGS_MAGIC;
    settings.version = TOF_SETTINGS_VERSION;
    preferences.begin(NVS_NAMESPACE, false);
    preferences.putBytes("tof", &settings, sizeof(settings));
    preferences.putString("ssid", deviceConfig.wifiSsid);
    preferences.putString("password", deviceConfig.wifiPassword);
    preferences.end();
    savePending = false;
    console.println("Settings saved");
}

static void loadSettings() {
    memset(&deviceConfig, 0, sizeof(deviceConfig));
    tofDefaults(settings);

    preferences.begin(NVS_NAMESPACE, true);
    TofSettings stored;
    if (preferences.getBytes("tof", &stored, sizeof(stored)) == sizeof(stored)
        && tofStoredValid(stored)) {
        settings = stored;
    }
    preferences.getString("ssid", deviceConfig.wifiSsid, sizeof(deviceConfig.wifiSsid));
    preferences.getString("password", deviceConfig.wifiPassword, sizeof(deviceConfig.wifiPassword));
    preferences.end();

    tofSanitize(settings);
}

// Write the settings once they have stopped changing.
static void saveLater() {
    savePending = true;
    saveDueMs = millis() + SETTINGS_SAVE_DELAY_MS;
}

// Carry out what a changed control asks for beyond its own value.
static void applyEffects(uint8_t effects) {
    if (effects & TOF_EFFECT_SENSOR) sensor.configure(settings);
    if (effects & TOF_EFFECT_ADVERT) net.updateMdns(settings.name, settings.rateHz);
    if (effects & TOF_EFFECT_RANGE) tofRangeReset(rangeTracker);
}

// Back to the factory picture and sensor settings. The name and WiFi stay:
// losing them would take the device off the network it is reset over.
static void resetSettings() {
    char name[DEVICE_NAME_MAXLEN + 1];
    strcpy(name, settings.name);
    tofDefaults(settings);
    strcpy(settings.name, name);
    applyEffects(TOF_EFFECT_SENSOR | TOF_EFFECT_ADVERT | TOF_EFFECT_RANGE);
    saveSettings();
    console.println("Picture and sensor settings reset to defaults");
}

// The device UUID, built from the WiFi MAC so that it is stable per board.
// The "8001" group sets it apart from the id the sink firmware builds from
// the same MAC ("8000"), should a board be flashed with one after the other.
static void makeDeviceId() {
    uint8_t mac[6];
    WiFi.macAddress(mac);
    snprintf(deviceId, sizeof(deviceId),
             "%02x%02x%02x%02x-%02x%02x-4000-8001-%02x%02x%02x%02x%02x%02x",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5],
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
}

// ============================================================================
// WATCHDOG
// ============================================================================

// Restart the board if loop() stops coming round: the sensor driver has
// waits with no way out (tof_sensor.h). The core feeds the watchdog before
// every pass through loop(); its own limit of 5 s is shorter than a start of
// the sensor, hence the new one.
static void startWatchdog() {
    esp_task_wdt_config_t config = {};
    config.timeout_ms = LOOP_WATCHDOG_S * 1000u;
    config.idle_core_mask = 0;
    config.trigger_panic = true;
    if (esp_task_wdt_reconfigure(&config) != ESP_OK) esp_task_wdt_init(&config);
    enableLoopWDT();
}

static const char* resetReasonText() {
    switch (resetReason) {
        case ESP_RST_POWERON:   return "power-on";
        case ESP_RST_SW:        return "reboot asked for";
        case ESP_RST_TASK_WDT:  return "watchdog: loop() had stopped, most likely in the sensor driver";
        case ESP_RST_PANIC:     return "crash";
        case ESP_RST_BROWNOUT:  return "supply voltage dropped";
        case ESP_RST_USB:       return "USB";
        case ESP_RST_EXT:       return "reset pin";
        case ESP_RST_INT_WDT:   return "interrupt watchdog: interrupts were held off too long";
        case ESP_RST_WDT:       return "a watchdog of the chip's own, not loop()'s";
        default:                return "not identified";
    }
}

// "Last restart: ..." for the console: the reason in words, then the core's
// number for it and the chip's code.
static void printResetReason() {
    console.printf("Last restart: %s (reason %d, chip code 0x%02X)\r\n",
                   resetReasonText(), (int)resetReason, (unsigned)resetChipCode);
}

// ============================================================================
// FRAMES
// ============================================================================

static void sendFrame() {
    for (TofStream& stream : protocol.streams) {
        if (!stream.used || !stream.active) continue;
        size_t length = ltpBuildRgbPacket(packet, sizeof(packet), ++stream.sequence,
                                          &pixels[0][0], TOF_OUT_PIXELS);
        if (net.sendUdp(stream.ip, stream.port, packet, length)) {
            stream.framesSent++;
            packetsSent++;
        } else {
            stream.sendFailures++;
            packetsFailed++;
        }
    }
}

static void onClientClosed(int client) {
    protocol.clientClosed(client);
}

// Steady: WiFi up and frames coming. Slow blink: no WiFi. Fast blink: WiFi
// but no frames from the sensor.
static void updateLed(uint32_t now) {
    static const int pin = STATUS_LED_PIN;
    if (pin < 0) return;
    bool lit = true;
    if (!net.isWifiConnected()) {
        lit = now % LED_NO_WIFI_MS < LED_NO_WIFI_MS / 2;
    } else if (!sensor.isRanging() || !haveZones || now - sensor.lastFrameAt() >= TOF_STALL_MS) {
        lit = now % LED_NO_SENSOR_MS < LED_NO_SENSOR_MS / 2;
    }
    digitalWrite(pin, lit ? STATUS_LED_ON : STATUS_LED_OFF);
}

// ============================================================================
// USB TERMINAL COMMANDS
// ============================================================================

void UsbTerminal::processCommand(const char* line) {
    console.println();

    char cmd[16];
    const char* args = "";
    const char* space = strchr(line, ' ');
    size_t cmdLen = space ? (size_t)(space - line) : strlen(line);
    if (cmdLen > sizeof(cmd) - 1) cmdLen = sizeof(cmd) - 1;
    memcpy(cmd, line, cmdLen);
    cmd[cmdLen] = '\0';
    if (space) {
        args = space + 1;
        while (*args == ' ') args++;
    }

    if (strcmp(cmd, "help") == 0) cmdHelp();
    else if (strcmp(cmd, "info") == 0 || strcmp(cmd, "status") == 0) cmdInfo();
    else if (strcmp(cmd, "zones") == 0) cmdZones();
    else if (strcmp(cmd, "controls") == 0) cmdControls();
    else if (strcmp(cmd, "get") == 0) cmdGet(args);
    else if (strcmp(cmd, "set") == 0) cmdSet(args);
    else if (strcmp(cmd, "wifi") == 0) cmdWifi(args);
    else if (strcmp(cmd, "name") == 0) cmdName(args);
    else if (strcmp(cmd, "save") == 0) saveSettings();
    else if (strcmp(cmd, "reset") == 0) resetSettings();
    else if (strcmp(cmd, "reboot") == 0) {
        if (savePending) saveSettings();
        console.println("Rebooting...");
        delay(REBOOT_DELAY_MS);
        ESP.restart();
    } else {
        console.printf("Unknown command: %s\r\n", cmd);
        console.println("Type 'help' for available commands");
    }
}

void UsbTerminal::cmdHelp() {
    console.println("Available commands:");
    console.println("  wifi <ssid> <password>  - Set WiFi credentials (saved at once)");
    console.println("  name <device name>      - Set the device name (saved at once)");
    console.println("  info                    - Show status: WiFi, sensor, streams");
    console.println("  zones                   - Show the last frame as distances in mm");
    console.println("  controls                - List every control and its value");
    console.println("  get <control>           - Show one control and its options");
    console.println("  set <control> <value>   - Change one control, e.g. set palette heat");
    console.println("  save                    - Write the settings to flash now");
    console.println("  reset                   - Picture and sensor settings to defaults");
    console.println("  reboot                  - Reboot the device");
    console.println("  help                    - Show this help");
}

static void printControl(TofControlId id) {
    const TofControlDef& def = TOF_CONTROLS[id];
    TofValue value = tofGet(settings, id);
    console.printf("  %-18s ", def.id);
    switch (value.kind) {
        case TofValue::BOOLEAN: console.printf("%-10s", value.boolean ? "true" : "false"); break;
        case TofValue::NUMBER:  console.printf("%-10g", value.number); break;
        case TofValue::TEXT:    console.printf("%-10s", value.text); break;
        default: break;
    }
    console.printf(" %s%s\r\n", def.description, def.readonly ? " (read-only)" : "");
}

void UsbTerminal::cmdControls() {
    for (uint8_t i = 0; i < TC_COUNT; i++) printControl((TofControlId)i);
}

void UsbTerminal::cmdGet(const char* args) {
    int index = tofFindControl(args);
    if (index < 0) {
        console.println("Usage: get <control>   ('controls' lists them)");
        return;
    }
    const TofControlDef& def = TOF_CONTROLS[index];
    printControl((TofControlId)index);
    if (def.type == TOF_NUMBER) {
        console.printf("      %g to %g %s\r\n", def.minValue,
                       tofControlMax(settings, (TofControlId)index), def.unit);
    }
    for (uint8_t j = 0; j < def.numOptions; j++) {
        console.printf("      %-10s %s\r\n", def.options[j].value, def.options[j].label);
    }
}

void UsbTerminal::cmdSet(const char* args) {
    char id[24];
    const char* space = strchr(args, ' ');
    size_t idLen = space ? (size_t)(space - args) : strlen(args);
    if (idLen == 0 || idLen > sizeof(id) - 1 || !space) {
        console.println("Usage: set <control> <value>");
        return;
    }
    memcpy(id, args, idLen);
    id[idLen] = '\0';
    int index = tofFindControl(id);
    if (index < 0) {
        console.printf("Unknown control: %s  ('controls' lists them)\r\n", id);
        return;
    }
    const char* text = space + 1;
    while (*text == ' ') text++;

    uint8_t effects = 0;
    char message[TOF_MESSAGE_SIZE];
    if (tofSet(settings, (TofControlId)index, tofText(text), &effects, message) != TOF_SET_OK) {
        console.printf("Not set: %s\r\n", message);
        return;
    }
    applyEffects(effects);
    saveLater();
    printControl((TofControlId)index);
}

void UsbTerminal::cmdInfo() {
    uint32_t now = millis();
    console.println("=== Device Status ===");
    console.printf("Name: %s\r\n", settings.name);
    console.printf("Device ID: %s\r\n", deviceId);
    console.printf("Firmware: %s %s\r\n", FIRMWARE_NAME, FIRMWARE_VERSION_TEXT);
    console.printf("Git: %s  Build: %s\r\n", GIT_COMMIT, BUILD_DATE);
    console.printf("Uptime: %lu sec\r\n", (unsigned long)(now / 1000));
    printResetReason();
    console.printf("WiFi SSID: %s\r\n", deviceConfig.wifiSsid);
    if (net.isWifiConnected()) {
        IPAddress ip = net.getIP();
        console.printf("IP Address: %u.%u.%u.%u  (%s.local)\r\n", ip[0], ip[1], ip[2], ip[3],
                       net.getHostName());
        console.printf("Signal: %d dBm\r\n", (int)net.getRSSI());
        console.printf("Control Port: %u (TCP), %d connection(s) open\r\n",
                       (unsigned)net.getPort(), net.clientCount());
    } else {
        console.println("WiFi: not connected");
    }

    console.println("--- Sensor ---");
    console.printf("Status: %s\r\n", sensor.statusText());
    console.printf("Frames: %lu (%lu by INT, %lu by polling), %u per second\r\n",
                   (unsigned long)sensor.frames, (unsigned long)sensor.framesByInterrupt,
                   (unsigned long)sensor.framesByPoll, (unsigned)sensor.measuredHz);
    if (sensor.hasInterruptPin() && sensor.frames > 0 && sensor.framesByInterrupt == 0) {
        console.println("  INT has not been seen: check the wire to D3. Polling instead.");
    }
    console.printf("Read errors: %lu  Stalls: %lu  Starts: %lu\r\n",
                   (unsigned long)sensor.readErrors, (unsigned long)sensor.stalls,
                   (unsigned long)sensor.starts);

    console.println("--- Streams ---");
    console.printf("Packets: %lu sent, %lu failed\r\n",
                   (unsigned long)packetsSent, (unsigned long)packetsFailed);
    if (protocol.streamCount() == 0) console.println("No subscribers");
    for (const TofStream& stream : protocol.streams) {
        if (!stream.used) continue;
        console.printf("  %s -> %u.%u.%u.%u:%u  %s, %lu sent, %lu failed\r\n", stream.id,
                       stream.ip[0], stream.ip[1], stream.ip[2], stream.ip[3],
                       (unsigned)stream.port, stream.active ? "running" : "paused",
                       (unsigned long)stream.framesSent, (unsigned long)stream.sendFailures);
    }
    console.printf("Free heap: %lu bytes\r\n", (unsigned long)ESP.getFreeHeap());
    console.println("Type 'zones' for what the sensor sees, 'controls' for the settings");
}

// The last frame as the picture shows it: after rotation and mirror, one
// number per output pixel. The way to find the right rotation: hold a hand
// at one edge of the sensor's view and see where the small numbers are.
void UsbTerminal::cmdZones() {
    if (!haveZones) {
        console.printf("No frame yet. Sensor: %s\r\n", sensor.statusText());
        return;
    }
    console.printf("%ux%u zones, frame %lu, %lu ms ago. Shown between %d and %d mm%s.\r\n",
                   (unsigned)zones.side, (unsigned)zones.side, (unsigned long)sensor.frames,
                   (unsigned long)(millis() - sensor.lastFrameAt()),
                   (int)lastLimits.nearMm, (int)lastLimits.farMm,
                   settings.autoRange ? " (auto range)" : "");
    console.println("Distances in mm, laid out as the picture; ---- is no valid target:");
    for (uint8_t y = 0; y < TOF_OUT_SIDE; y++) {
        for (uint8_t x = 0; x < TOF_OUT_SIDE; x++) {
            uint8_t zone = tofZoneIndex(x, y, zones.side, settings.rotation, settings.mirror != 0);
            if (zones.valid[zone]) console.printf(" %5d", (int)zones.mm[zone]);
            else console.print("  ----");
        }
        console.println();
    }
}

void UsbTerminal::cmdWifi(const char* args) {
    if (strlen(args) == 0) {
        console.println("Usage: wifi <ssid> <password>");
        console.printf("Current SSID: %s\r\n", deviceConfig.wifiSsid);
        return;
    }
    const char* space = strchr(args, ' ');
    size_t ssidLen = space ? (size_t)(space - args) : strlen(args);
    if (ssidLen > sizeof(deviceConfig.wifiSsid) - 1) ssidLen = sizeof(deviceConfig.wifiSsid) - 1;
    memcpy(deviceConfig.wifiSsid, args, ssidLen);
    deviceConfig.wifiSsid[ssidLen] = '\0';
    strncpy(deviceConfig.wifiPassword, space ? space + 1 : "", sizeof(deviceConfig.wifiPassword) - 1);
    deviceConfig.wifiPassword[sizeof(deviceConfig.wifiPassword) - 1] = '\0';

    console.printf("WiFi credentials set: %s\r\n", deviceConfig.wifiSsid);
    saveSettings();
    console.println("Use 'reboot' to connect");
}

void UsbTerminal::cmdName(const char* args) {
    if (strlen(args) == 0) {
        console.printf("Current name: %s\r\n", settings.name);
        return;
    }
    if (!tofSetName(settings, args)) {
        console.println("Name not set: it needs at least one printable character");
        return;
    }
    net.updateMdns(settings.name, settings.rateHz);
    console.printf("Device name set to: %s\r\n", settings.name);
    saveSettings();
    console.println("The mDNS host name follows at the next reboot");
}

// ============================================================================
// SETUP AND LOOP
// ============================================================================

void setup() {
    Serial.begin(SERIAL_BAUD);
    delay(100);

    static const int ledPin = STATUS_LED_PIN;
    if (ledPin >= 0) {
        pinMode(ledPin, OUTPUT);
        digitalWrite(ledPin, STATUS_LED_OFF);
    }

#if USE_EXTERNAL_ANTENNA
    // The core has already chosen the ceramic antenna (variant.cpp); switch
    // the RF path to the U.FL socket.
    pinMode(WIFI_ANT_CONFIG, OUTPUT);
    digitalWrite(WIFI_ANT_CONFIG, HIGH);
#endif

    resetReason = esp_reset_reason();
    resetChipCode = (int)esp_rom_get_reset_reason(0);
    console.println();
    console.println("LTP ToF Source starting...");
    printResetReason();

    loadSettings();
    tofRangeReset(rangeTracker);

    // The device id comes from the MAC, which needs WiFi initialised.
    WiFi.mode(WIFI_STA);
    makeDeviceId();
    console.printf("Device ID: %s\r\n", deviceId);

    // Stream ids start at a random number, so that a controller's stop for a
    // stream from before a reboot cannot hit a new one.
    protocol.begin(&settings, deviceId, esp_random());
    net.onClientClosed(onClientClosed);

    tofHostName(settings.name, hostName, sizeof(hostName));
    if (strlen(deviceConfig.wifiSsid) > 0) {
        net.begin(deviceConfig.wifiSsid, deviceConfig.wifiPassword, hostName);
    } else {
        console.println("WiFi: No credentials configured. Use: wifi <ssid> <password>");
    }

    startWatchdog();
    sensor.begin(settings, resetReason == ESP_RST_TASK_WDT ? TOF_AFTER_WATCHDOG_MS : 0);
    terminal.begin();
}

void loop() {
    terminal.update();
    net.update();

    // Advertise once WiFi is up.
    if (net.isWifiConnected() && !advertised) {
        net.startMdns(deviceId, settings.name, settings.rateHz);
        advertised = true;
    }

    // Control channel.
    for (int n = 0; n < MESSAGES_PER_LOOP; n++) {
        int client;
        bool tooLong;
        const char* line = net.readLine(&client, &tooLong);
        if (!line) break;
        size_t length = tooLong ? protocol.lineTooLong(reply, sizeof(reply))
                                : protocol.handleLine(line, client, reply, sizeof(reply));
        net.sendTo(client, reply, length);
    }
    if (protocol.takeChanged()) saveLater();
    applyEffects(protocol.takeEffects());

    // Sensor: each ranging frame becomes one picture, sent to every stream.
    if (sensor.update(millis(), zones)) {
        haveZones = true;
        lastLimits = tofRender(zones, tofView(settings), rangeTracker, pixels);
        sendFrame();
    }

    uint32_t now = millis();
    if (savePending && (int32_t)(now - saveDueMs) >= 0) saveSettings();
    updateLed(now);

    delay(LOOP_IDLE_MS);
}
