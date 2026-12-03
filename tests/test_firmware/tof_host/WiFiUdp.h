// Stand-in for WiFiUDP: one real UDP socket, datagrams sent as they are.
#ifndef TOF_HOST_WIFIUDP_H
#define TOF_HOST_WIFIUDP_H

#include <vector>
#include "WiFi.h"

class WiFiUDP {
public:
    int beginPacket(IPAddress ip, uint16_t port) {
        if (fd < 0) fd = socket(AF_INET, SOCK_DGRAM, 0);
        if (fd < 0) return 0;
        destination = {};
        destination.sin_family = AF_INET;
        destination.sin_port = htons(port);
        uint8_t bytes[4] = { ip[0], ip[1], ip[2], ip[3] };
        memcpy(&destination.sin_addr.s_addr, bytes, sizeof(bytes));
        payload.clear();
        return 1;
    }
    size_t write(const uint8_t* data, size_t length) {
        payload.insert(payload.end(), data, data + length);
        return length;
    }
    int endPacket() {
        ssize_t sent = sendto(fd, payload.data(), payload.size(), 0,
                              (sockaddr*)&destination, sizeof(destination));
        return sent == (ssize_t)payload.size() ? 1 : 0;
    }

private:
    int fd = -1;
    sockaddr_in destination;
    std::vector<uint8_t> payload;
};

#endif
