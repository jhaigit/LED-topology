/**
 * LTP ToF Source - WiFi, the control connections, mDNS and the data socket
 *
 * WiFi station with reconnection, a TCP server that holds several control
 * connections at once (newline-delimited JSON, one line buffer each), the
 * mDNS advertisement as an LTP source, and a UDP socket for the frames.
 *
 * Grown from wifi_transport.h of ltp_esp32c3_oled. What differs: the service
 * is _ltp-source, lines are handed out as C strings with their connection's
 * number, a line that does not fit is reported instead of being cut short,
 * closed connections are reported so that their streams can be stopped, and
 * connections get TCP keep-alive so that a peer that vanished is noticed.
 */

#ifndef NET_TRANSPORT_H
#define NET_TRANSPORT_H

#include <Arduino.h>
#include <WiFi.h>
#include <WiFiUdp.h>
#include <ESPmDNS.h>
#if defined(ARDUINO_ARCH_ESP32)
#include <lwip/sockets.h>
#endif
#include "config.h"
#include "console.h"

#define MDNS_SERVICE    "_ltp-source"
#define MDNS_PROTOCOL   "_tcp"
#define HOST_NAME_SIZE  40

enum class WifiState {
    DISCONNECTED,
    CONNECTING,
    CONNECTED
};

class NetTransport {
public:
    NetTransport(uint16_t tcpPort = TCP_SERVER_PORT)
        : server(tcpPort)
        , serverPort(tcpPort)
    {}

    // Called with a connection's number when it has closed.
    void onClientClosed(void (*handler)(int)) { closedHandler = handler; }

    bool begin(const char* ssid, const char* password, const char* host) {
        if (strlen(ssid) == 0) {
            console.println("WiFi: No SSID configured");
            return false;
        }
        strncpy(hostName, host, sizeof(hostName) - 1);
        hostName[sizeof(hostName) - 1] = '\0';

        // The host name must be set before WiFi.mode() for DHCP to use it.
        WiFi.setHostname(hostName);
        WiFi.mode(WIFI_STA);
        WiFi.begin(ssid, password);

        state = WifiState::CONNECTING;
        connectStartTime = millis();
        configured = true;
        console.printf("WiFi: Connecting to %s...\r\n", ssid);
        return true;
    }

    // Call from loop(): follows the WiFi link, takes new connections and
    // clears away closed ones.
    void update() {
        switch (state) {
            case WifiState::CONNECTING:
                if (WiFi.status() == WL_CONNECTED) {
                    state = WifiState::CONNECTED;
                    IPAddress ip = WiFi.localIP();
                    console.printf("WiFi: Connected! IP: %u.%u.%u.%u\r\n", ip[0], ip[1], ip[2], ip[3]);
                    server.begin();
                    console.printf("WiFi: TCP server started on port %u\r\n", (unsigned)serverPort);
                } else if (millis() - connectStartTime >= WIFI_CONNECT_TIMEOUT) {
                    console.println("WiFi: Connection timeout");
                    state = WifiState::DISCONNECTED;
                    lastReconnectAttempt = millis();
                }
                break;

            case WifiState::CONNECTED:
                if (WiFi.status() != WL_CONNECTED) {
                    console.println("WiFi: Disconnected");
                    state = WifiState::DISCONNECTED;
                    lastReconnectAttempt = millis();
                    closeAllClients();
                    break;
                }
                acceptClient();
                sweepClients();
                break;

            case WifiState::DISCONNECTED:
                if (configured && millis() - lastReconnectAttempt >= WIFI_RECONNECT_DELAY) {
                    console.println("WiFi: Attempting reconnection...");
                    WiFi.reconnect();
                    state = WifiState::CONNECTING;
                    connectStartTime = millis();
                    lastReconnectAttempt = millis();
                }
                break;
        }
    }

    // Advertise as an LTP source. The fields are those of libltp's
    // SourceAdvertiser; the controller reads the image size from `output`.
    void startMdns(const char* deviceId, const char* displayName, int rate) {
        if (mdnsStarted) return;
        if (!MDNS.begin(hostName)) {
            console.println("mDNS: Failed to start");
            return;
        }
        MDNS.addService(MDNS_SERVICE, MDNS_PROTOCOL, serverPort);
        setTxt("ver", PROTOCOL_VERSION);
        setTxt("desc", DEVICE_DESCRIPTION);
        setTxt("id", deviceId);
        setTxt("ctrl", "1");
        setTxt("output", "8x8");
        setTxt("color", "rgb");
        setTxt("mode", "stream");
        setTxt("data", "visual");
        mdnsStarted = true;
        updateMdns(displayName, rate);
        console.printf("mDNS: Started as %s.local, service %s.%s\r\n",
                       hostName, MDNS_SERVICE, MDNS_PROTOCOL);
    }

    // Refresh the advertised fields that settings can change.
    void updateMdns(const char* displayName, int rate) {
        if (!mdnsStarted) return;
        char text[8];
        setTxt("name", displayName);
        snprintf(text, sizeof(text), "%d", rate);
        setTxt("rate", text);
    }

    // The next complete line from any connection, or nullptr. `client` gets
    // the connection's number. `tooLong` is set when the line did not fit:
    // the returned text is then only its beginning. The text stays valid
    // until the next call.
    const char* readLine(int* client, bool* tooLong) {
        for (int n = 0; n < MAX_TCP_CLIENTS; n++) {
            // Start after the connection served last, so none is starved.
            int i = (lastServed + 1 + n) % MAX_TCP_CLIENTS;
            if (!open[i]) continue;
            while (clients[i].available()) {
                char c = (char)clients[i].read();
                if (c == '\n') {
                    lineBuffers[i][linePos[i]] = '\0';
                    *client = i;
                    *tooLong = overflow[i];
                    bool empty = linePos[i] == 0 && !overflow[i];
                    linePos[i] = 0;
                    overflow[i] = false;
                    if (empty) continue;        // a bare newline is not a message
                    lastServed = i;
                    return lineBuffers[i];
                }
                if (c == '\r') continue;
                if (linePos[i] < CLIENT_LINE_BUFFER_SIZE - 1) lineBuffers[i][linePos[i]++] = c;
                else overflow[i] = true;
            }
        }
        return nullptr;
    }

    void sendTo(int client, const char* data, size_t length) {
        if (client < 0 || client >= MAX_TCP_CLIENTS || !open[client]) return;
        if (clients[client].connected()) clients[client].write((const uint8_t*)data, length);
    }

    // One datagram. False if the stack would not take it.
    bool sendUdp(const uint8_t ip[4], uint16_t port, const uint8_t* data, size_t length) {
        if (state != WifiState::CONNECTED) return false;
        if (!udp.beginPacket(IPAddress(ip[0], ip[1], ip[2], ip[3]), port)) return false;
        udp.write(data, length);
        return udp.endPacket() == 1;
    }

    int clientCount() const {
        int count = 0;
        for (int i = 0; i < MAX_TCP_CLIENTS; i++) if (open[i]) count++;
        return count;
    }

    WifiState getState() const { return state; }
    bool isWifiConnected() const { return state == WifiState::CONNECTED; }
    IPAddress getIP() const { return WiFi.localIP(); }
    int32_t getRSSI() const { return WiFi.RSSI(); }
    uint16_t getPort() const { return serverPort; }
    const char* getHostName() const { return hostName; }

private:
    WiFiServer server;
    WiFiClient clients[MAX_TCP_CLIENTS];
    WiFiUDP udp;
    uint16_t serverPort;
    WifiState state = WifiState::DISCONNECTED;
    bool configured = false;
    uint32_t connectStartTime = 0;
    uint32_t lastReconnectAttempt = 0;
    bool mdnsStarted = false;
    char hostName[HOST_NAME_SIZE] = "";
    void (*closedHandler)(int) = nullptr;

    bool open[MAX_TCP_CLIENTS] = {};
    bool overflow[MAX_TCP_CLIENTS] = {};
    size_t linePos[MAX_TCP_CLIENTS] = {};
    char lineBuffers[MAX_TCP_CLIENTS][CLIENT_LINE_BUFFER_SIZE];
    int lastServed = MAX_TCP_CLIENTS - 1;

    // Set, or replace, one TXT record of the source service.
    static void setTxt(const char* key, const char* value) {
        MDNS.addServiceTxt(MDNS_SERVICE, MDNS_PROTOCOL, key, value);
    }

    void acceptClient() {
        WiFiClient newClient = server.accept();
        if (!newClient) return;

        int slot = -1;
        for (int i = 0; i < MAX_TCP_CLIENTS; i++) {
            if (!open[i]) { slot = i; break; }
        }
        if (slot < 0) {
            console.println("WiFi: Max clients reached, rejecting connection");
            newClient.stop();
            return;
        }

        clients[slot] = newClient;
        open[slot] = true;
        linePos[slot] = 0;
        overflow[slot] = false;

        // Replies are single lines: send them at once.
        clients[slot].setNoDelay(true);
        int on = 1;
        int idle = KEEPALIVE_IDLE_S;
        int interval = KEEPALIVE_INTERVAL_S;
        int count = KEEPALIVE_COUNT;
        clients[slot].setSocketOption(SOL_SOCKET, SO_KEEPALIVE, &on, sizeof(on));
        clients[slot].setSocketOption(IPPROTO_TCP, TCP_KEEPIDLE, &idle, sizeof(idle));
        clients[slot].setSocketOption(IPPROTO_TCP, TCP_KEEPINTVL, &interval, sizeof(interval));
        clients[slot].setSocketOption(IPPROTO_TCP, TCP_KEEPCNT, &count, sizeof(count));

        IPAddress ip = clients[slot].remoteIP();
        console.printf("WiFi: Client %d connected from %u.%u.%u.%u (%d open)\r\n",
                       slot, ip[0], ip[1], ip[2], ip[3], clientCount());
    }

    void closeClient(int i) {
        clients[i].stop();
        open[i] = false;
        linePos[i] = 0;
        overflow[i] = false;
        if (closedHandler) closedHandler(i);
    }

    // Clear away connections the other end has closed. One that still has
    // unread data is left for readLine() first: a peer may send a request
    // and close without waiting.
    void sweepClients() {
        for (int i = 0; i < MAX_TCP_CLIENTS; i++) {
            if (open[i] && !clients[i].connected() && !clients[i].available()) {
                console.printf("WiFi: Client %d disconnected\r\n", i);
                closeClient(i);
            }
        }
    }

    void closeAllClients() {
        for (int i = 0; i < MAX_TCP_CLIENTS; i++) {
            if (open[i]) closeClient(i);
        }
    }
};

#endif // NET_TRANSPORT_H
