// Stand-in for the mDNS responder: nothing is sent; what the firmware would
// advertise is logged, for the tests to hold against what the controller reads.
#ifndef TOF_HOST_ESPMDNS_H
#define TOF_HOST_ESPMDNS_H

#include "Arduino.h"

class MDNSResponder {
public:
    bool begin(const char* hostName) { hostLog("mdns begin %s", hostName); return true; }
    bool addService(const char* service, const char* protocol, uint16_t port) {
        hostLog("mdns service %s.%s port %u", service, protocol, (unsigned)port);
        return true;
    }
    void addServiceTxt(const char* service, const char* protocol, const char* key, const char* value) {
        hostLog("mdns txt %s.%s %s=%s", service, protocol, key, value);
    }
};
extern MDNSResponder MDNS;

#endif
