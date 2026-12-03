// Stand-in for the ESP32 WiFi library: real TCP and UDP sockets on the
// loopback interface, so that the Python LTP code can talk to the firmware.
//
// The TCP server listens on the port named by TOF_HOST_TCP_PORT (0 or unset:
// any free port) whatever port the firmware asked for, and the harness logs
// the port it got as "HOST: listening <port>". The WiFi link is up unless the
// harness is told `!wifi down`.
//
// connected() of a client whose peer has closed with data still unread says
// yes until the data is read, as the ESP32 core does for a connection closed
// in the ordinary way. After a reset it does not, and other cores differ, so
// the sketch must not lean on it: `!closed early` makes connected() say no the
// moment the peer has gone, read or not.

#ifndef TOF_HOST_WIFI_H
#define TOF_HOST_WIFI_H

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <memory>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <unistd.h>
#include "Arduino.h"

#define WIFI_STA        1
#define WL_CONNECTED    3
#define WL_DISCONNECTED 6

extern bool hostWifiUp;
extern bool hostClosedShowsEarly;

class WiFiClass {
public:
    void setHostname(const char* name) { hostLog("wifi hostname %s", name); }
    void mode(int) {}
    void begin(const char* ssid, const char*) { hostLog("wifi begin %s", ssid); }
    void reconnect() { hostLog("wifi reconnect"); }
    int status() { return hostWifiUp ? WL_CONNECTED : WL_DISCONNECTED; }
    IPAddress localIP() { return IPAddress(127, 0, 0, 1); }
    int32_t RSSI() { return -50; }
    void macAddress(uint8_t* mac) {
        static const uint8_t fixed[6] = { 0x24, 0x6f, 0x28, 0x0a, 0x0b, 0x0c };
        memcpy(mac, fixed, sizeof(fixed));
    }
};
extern WiFiClass WiFi;

// A TCP connection. Copies share the socket, as WiFiClient's do; the last
// copy to go, or stop(), closes it.
class WiFiClient {
public:
    WiFiClient() {}
    explicit WiFiClient(int fd) : handle(std::make_shared<Handle>(fd)) {}

    explicit operator bool() const { return handle && handle->fd >= 0; }

    // Open, or closed by the peer with data still to be read (but see
    // hostClosedShowsEarly, at the top).
    bool connected() {
        if (!*this) return false;
        if (hostClosedShowsEarly) {
            struct pollfd peer = { handle->fd, POLLRDHUP, 0 };
            if (poll(&peer, 1, 0) > 0 && (peer.revents & (POLLRDHUP | POLLHUP | POLLERR))) return false;
        }
        char peeked;
        ssize_t got = recv(handle->fd, &peeked, 1, MSG_PEEK | MSG_DONTWAIT);
        if (got > 0) return true;
        if (got == 0) return false;
        return errno == EAGAIN || errno == EWOULDBLOCK;
    }

    int available() {
        if (!*this) return 0;
        int waiting = 0;
        if (ioctl(handle->fd, FIONREAD, &waiting) < 0) return 0;
        return waiting;
    }

    int read() {
        if (!*this) return -1;
        uint8_t c;
        return recv(handle->fd, &c, 1, MSG_DONTWAIT) == 1 ? c : -1;
    }

    size_t write(const uint8_t* data, size_t length) {
        if (!*this) return 0;
        size_t sent = 0;
        while (sent < length) {
            ssize_t n = send(handle->fd, data + sent, length - sent, MSG_NOSIGNAL);
            if (n <= 0) break;
            sent += (size_t)n;
        }
        return sent;
    }

    void stop() {
        if (handle) handle->close();
        handle.reset();
    }

    IPAddress remoteIP() {
        sockaddr_in peer;
        socklen_t length = sizeof(peer);
        if (!*this || getpeername(handle->fd, (sockaddr*)&peer, &length) < 0) return IPAddress();
        const uint8_t* b = (const uint8_t*)&peer.sin_addr.s_addr;
        return IPAddress(b[0], b[1], b[2], b[3]);
    }

    int setNoDelay(bool on) {
        int value = on ? 1 : 0;
        return setSocketOption(IPPROTO_TCP, TCP_NODELAY, &value, sizeof(value));
    }

    int setSocketOption(int level, int option, const void* value, size_t length) {
        if (!*this) return -1;
        int result = setsockopt(handle->fd, level, option, value, (socklen_t)length);
        hostLog("sockopt level=%d option=%d value=%d %s", level, option, *(const int*)value,
                result == 0 ? "ok" : "failed");
        return result;
    }

private:
    struct Handle {
        int fd;
        explicit Handle(int f) : fd(f) {}
        ~Handle() { close(); }
        void close() { if (fd >= 0) { ::close(fd); fd = -1; } }
    };
    std::shared_ptr<Handle> handle;
};

class WiFiServer {
public:
    explicit WiFiServer(uint16_t) {}

    void begin() {
        if (fd >= 0) return;
        const char* wanted = getenv("TOF_HOST_TCP_PORT");
        fd = socket(AF_INET, SOCK_STREAM, 0);
        int on = 1;
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &on, sizeof(on));
        sockaddr_in address = {};
        address.sin_family = AF_INET;
        address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        address.sin_port = htons((uint16_t)(wanted ? atoi(wanted) : 0));
        if (bind(fd, (sockaddr*)&address, sizeof(address)) < 0 || listen(fd, 16) < 0) {
            hostLog("listen failed: %s", strerror(errno));
            exit(2);
        }
        fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK);
        socklen_t length = sizeof(address);
        getsockname(fd, (sockaddr*)&address, &length);
        hostLog("listening %u", (unsigned)ntohs(address.sin_port));
    }

    WiFiClient accept() {
        if (fd < 0) return WiFiClient();
        int client = ::accept(fd, nullptr, nullptr);
        return client < 0 ? WiFiClient() : WiFiClient(client);
    }

private:
    int fd = -1;
};

#endif
