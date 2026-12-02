// Wi-Fi setup, mDNS Hub discovery, keep-alive TLS client, and Spoolwarden Hub API calls.
#pragma once

#include <Arduino.h>
#include <WiFiClientSecure.h>
#include <cstdint>
#include <string>

#include "reader_state.h"

void initHubUrls(ReaderState& st);
void connectWifi(ReaderState& st);
void ensureMdns(ReaderState& st);

bool hubConnect(ReaderState& st, WiFiClientSecure& tls, uint32_t budgetMs);
int  apiRequest(ReaderState& st, const String& url, const char* body, String& resp,
                bool quick = false, uint32_t boundMs = 0);

bool fetchSlots(ReaderState& st, const std::string& label, bool quick);
void refreshLists(ReaderState& st, bool quick = false, uint32_t boundMs = 0);

void sendScan(ReaderState& st, const String& uid);
void sendUnload(ReaderState& st);
void syncRemoteConfig(ReaderState& st);
