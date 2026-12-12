// Wi-Fi setup, mDNS Hub discovery, keep-alive TLS client, and Spoolwarden Hub API calls.
#include "hub_client.h"

#include <ESPmDNS.h>
#include <WiFi.h>
#include <cstdio>
#include <utility>

#include "buzzer.h"
#include "hub_address.h"
#include "nvs_store.h"
#include "oled_ui.h"
#include "ota_updater.h"
#include "reader_api.h"
#include "reader_config.h"
#include "settings.h"

using namespace reader;

namespace {

ReaderState* s_mdnsState = nullptr;

void startMdns(ReaderState& st) {
  String name = "fk-reader-" + String((uint32_t)(ESP.getEfuseMac() >> 24) & 0xFFFFFF, HEX);
  st.mdnsUp = MDNS.begin(name.c_str());
}

bool mdnsLookup(const std::string& host, uint32_t timeoutMs, std::string& ip) {
  if (!s_mdnsState) return false;
  ensureMdns(*s_mdnsState);
  if (!s_mdnsState->mdnsUp) return false;
  std::string name = host;
  if (!name.empty() && name.back() == '.') name.pop_back();
  name.erase(name.size() - 6);  // ".local": the library takes the bare name
  IPAddress a = MDNS.queryHost(name.c_str(), timeoutMs);
  if (a == IPAddress((uint32_t)0)) return false;
  ip = a.toString().c_str();
  return true;
}

// A String sink that refuses bytes past `cap`, so a huge (or endless chunked)
// reply cannot exhaust the heap; HTTPClient::writeToStream stops on the refusal.
class CappedString : public Stream {
 public:
  CappedString(String& s, size_t cap) : s_(s), cap_(cap) {}
  bool over = false;
  size_t write(uint8_t c) override { return write(&c, 1); }
  size_t write(const uint8_t* b, size_t n) override {
    if (s_.length() + n > cap_) { over = true; return 0; }
    s_.concat((const char*)b, n);
    return n;
  }
  int available() override { return 0; }
  int read() override { return -1; }
  int peek() override { return -1; }
 private:
  String& s_;
  size_t cap_;
};

bool refreshListsNow(ReaderState& st, bool quick, uint32_t boundMs) {
  if (WiFi.status() != WL_CONNECTED) { st.serverOk = false; return false; }
  std::string wantPrinter = !st.savedPrinter.empty()
      ? st.savedPrinter
      : (st.g_rcfg.defaultPrinter[0]
             ? std::string(st.g_rcfg.defaultPrinter)
             : (st.curPrinter() ? st.curPrinter()->id : std::string()));
  std::string wantLabel = wantedLabel(st.savedLabel,
                                      st.curSlot() ? st.curSlot()->label : std::string(),
                                      st.settleAt != 0 && st.menu.mode == MODE_SLOTS);
  String resp;
  int code = apiRequest(st, st.urls.printers, nullptr, resp, quick, boundMs);
  st.boot.server(code);
  st.printersOff = code == 409;  // module_off: the Hub is there, its printer features are off
  if (boundMs) {
    // The Hub's answer, as soon as it is known.
    Serial.println(helloLine(FW_BUILD_NUM, true, st.boot.wifiText(), st.boot.serverText()).c_str());
  }
  bool ok = code == 200 && parsePrinters(resp.c_str(), st.printers);
  resp = "";
  if (!ok) {
    Serial.printf("printers: HTTP %d\n", code);
    st.serverOk = false;
    return false;
  }
  int i = findPrinter(st.printers, wantPrinter);
  st.menu.printer = i < 0 ? 0 : i;
  st.serverOk = fetchSlots(st, wantLabel, quick || boundMs != 0);
  return st.serverOk;
}

}  // namespace

void initHubUrls(ReaderState& st) {
  const char* base = st.cfg.base.c_str();
  st.urls.printers  = joinUrl(base, "printers").c_str();
  st.urls.scan      = joinUrl(base, "scan").c_str();
  st.urls.unload    = joinUrl(base, "unload").c_str();
  st.urls.healthz   = joinUrl(base, "healthz").c_str();
  st.urls.manifest  = joinUrl(base, "fw/manifest.json").c_str();
  st.urls.bin       = joinUrl(base, "fw/firmware.bin").c_str();
  st.urls.config    = joinUrl(base, "config").c_str();
  st.urls.configAck = joinUrl(base, "config/ack").c_str();
}

void connectWifi(ReaderState& st) {
  WiFi.mode(WIFI_STA);
  WiFi.onEvent([&st](arduino_event_id_t, arduino_event_info_t) { st.wifiGotIp = true; },
               ARDUINO_EVENT_WIFI_STA_GOT_IP);
  // With several access points on one network name, join the strongest, not the first one heard.
  WiFi.setScanMethod(WIFI_ALL_CHANNEL_SCAN);
  WiFi.setSortMethod(WIFI_CONNECT_AP_BY_SIGNAL);
  WiFi.begin(st.cfg.ssid.c_str(), st.cfg.pass.c_str());
  // Power saving off: with it on, a reader at the edge of its range misses the Hub's replies.
  WiFi.setSleep(false);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < WIFI_CONNECT_TIMEOUT_MS) {
    serialPoll(st);
    delay(250);
  }
  st.boot.wifi(WiFi.status() == WL_CONNECTED);
  // Wi-Fi is known before the Hub is called: say so now (the Hub check can take its full bound).
  Serial.println(helloLine(FW_BUILD_NUM, true, st.boot.wifiText(), st.boot.serverText()).c_str());
  ensureMdns(st);
}

void ensureMdns(ReaderState& st) {
  if (!mdnsNeedsStart(WiFi.status() == WL_CONNECTED, st.mdnsUp, st.wifiGotIp)) return;
  st.wifiGotIp = false;
  if (st.mdnsUp) MDNS.end();
  startMdns(st);
}

bool hubConnect(ReaderState& st, WiFiClientSecure& tls, uint32_t budgetMs) {
  BaseParts bp = parseBase(st.cfg.base);
  if (!bp.ok || !isLocalName(bp.host)) return true;  // non-.local: by name in HTTPClient
  ensureMdns(st);
  if (tls.connected()) return true;
  uint32_t t0 = millis();
  std::string hubIp = st.g_rcfg.hubIp[0] ? std::string(st.g_rcfg.hubIp) : st.cfg.hubIp;
  s_mdnsState = &st;
  std::vector<HubAddress> list = hubAddresses(st.cfg.base, hubIp, st.hubIpNow,
                                              mdnsSliceMs(budgetMs), mdnsLookup);
  tls.setHandshakeTimeout(HANDSHAKE_S);
  for (size_t i = 0; i < list.size(); i++) {
    uint32_t ms = connectSliceMs(budgetMs, millis() - t0, list.size() - i);
    IPAddress ip;
    if (!ms || !ip.fromString(list[i].ip.c_str())) continue;
    tls.setConnectionTimeout(ms);
    if (tls.connect(ip, list[i].port, list[i].host.c_str(), st.rootCa(), nullptr, nullptr)) {
      if (list[i].ip != st.hubIpNow) {
        Serial.printf("hub %s -> %s (%s)\n", bp.host.c_str(), list[i].ip.c_str(),
                      list[i].source == ADDR_MDNS ? "mDNS" : "hub_ip");
      }
      st.hubIpNow = list[i].ip;
      return true;
    }
    char tlsErr[120] = "";
    int tlsCode = tls.lastError(tlsErr, sizeof(tlsErr));
    Serial.printf("hub %s: %s did not answer (mbedtls=%d %s, ip=%s, rssi=%d)\n",
                  bp.host.c_str(), list[i].ip.c_str(), tlsCode, tlsErr,
                  WiFi.localIP().toString().c_str(), WiFi.RSSI());
  }
  if (list.empty()) Serial.printf("hub %s: no address\n", bp.host.c_str());
  st.hubIpNow.clear();  // look it up again on the next connect
  return false;
}

int apiRequest(ReaderState& st, const String& url, const char* body, String& resp,
               bool quick, uint32_t boundMs) {
  int code = -1;
  uint32_t readMs    = boundMs ? boundMs : quick ? LIST_QUICK_TIMEOUT_MS : API_READ_TIMEOUT_MS;
  uint32_t connectMs = boundMs ? boundMs : quick ? LIST_QUICK_TIMEOUT_MS : API_CONNECT_TIMEOUT_MS;
  int maxAttempts = (quick || boundMs) ? 1 : 2;
  for (int attempt = 0; attempt < maxAttempts; attempt++) {
    bool reused = st.apiTls.connected();
    st.apiHttp.setReuse(true);
    st.apiHttp.setTimeout(readMs);
    st.apiHttp.setConnectTimeout(connectMs);
    if (!st.apiHttp.begin(st.apiTls, url) || !hubConnect(st, st.apiTls, connectMs)) {
      st.apiHttp.end();
      st.apiTls.stop();
      if (reused && maxAttempts == 1) maxAttempts = 2;
      continue;
    }
    st.apiHttp.addHeader("X-Auth-Token", st.cfg.token.c_str());
    char buildHdr[24];
    snprintf(buildHdr, sizeof(buildHdr), "%lld", (long long)FW_BUILD_NUM);
    st.apiHttp.addHeader("X-Reader-Build", buildHdr);
    if (body) {
      st.apiHttp.addHeader("Content-Type", "application/json");
      code = st.apiHttp.POST(body);
    } else {
      code = st.apiHttp.GET();
    }
    if (code <= 0) {
      char tlsErr[120] = "";
      int tlsCode = st.apiTls.lastError(tlsErr, sizeof(tlsErr));
      Serial.printf("api %s failed: %d | mbedtls=%d %s | ip=%s | WiFi %s RSSI %d\n",
                    url.c_str(), code, tlsCode, tlsErr, WiFi.localIP().toString().c_str(),
                    WiFi.status() == WL_CONNECTED ? "up" : "DOWN", WiFi.RSSI());
    }
    if (code > 0) {
      resp = "";
      int len = st.apiHttp.getSize();  // -1 = unknown (chunked)
      if (responseTooBig(len)) {
        Serial.printf("%s: reply of %d bytes refused\n", url.c_str(), len);
        st.apiHttp.end();
        st.apiTls.stop();
        return HTTP_TOO_BIG;
      }
      if (len > 0) resp.reserve(len);
      CappedString sink(resp, MAX_RESPONSE_BYTES);
      int r = st.apiHttp.writeToStream(&sink);
      if (r < 0 || sink.over) {
        Serial.printf("%s: reply over %u bytes or cut (%d)\n",
                      url.c_str(), (unsigned)MAX_RESPONSE_BYTES, r);
        resp = "";
        st.apiHttp.end();
        st.apiTls.stop();
        return sink.over ? HTTP_TOO_BIG : r;
      }
      st.apiHttp.end();
      return code;
    }
    st.apiHttp.end();
    st.apiTls.stop();
    if (reused && maxAttempts == 1) maxAttempts = 2;
  }
  return code;
}

bool fetchSlots(ReaderState& st, const std::string& label, bool quick) {
  const PrinterEntry* p = st.curPrinter();
  if (!p) {
    st.slotCache.apply("", false, {});
    st.menu.slot = 0;
    return false;
  }
  String resp;
  String url = joinUrl(st.cfg.base.c_str(), "printers/" + urlEncode(p->id) + "/slots").c_str();
  int code = apiRequest(st, url, nullptr, resp, quick);
  std::vector<SlotEntry> fresh;
  bool ok = code == 200 && parseSlots(resp.c_str(), fresh);
  resp = "";  // free the text before keeping the list
  if (!ok) Serial.printf("slots %s: HTTP %d\n", p->id.c_str(), code);
  st.slotCache.apply(p->id, ok, std::move(fresh));
  if (ok) {
    int i = findSlot(st.slots(), label);
    st.menu.slot = i < 0 ? 0 : i;
  }
  return ok;
}

void refreshLists(ReaderState& st, bool quick, uint32_t boundMs) {
  bool ok = refreshListsNow(st, quick, boundMs);
  st.listsAt = millis();
  st.listFails = ok ? 0 : st.listFails + 1;
}

void sendScan(ReaderState& st, const String& uid) {
  const PrinterEntry* p = st.curPrinter();
  const SlotEntry* s = st.curSlot();
  if (WiFi.status() != WL_CONNECTED) {
    showResult(st, "Scan", "No WiFi", true);
    buzzPlay(st, BuzzPattern::ERROR);
    return;
  }
  if (!p || !s) {
    // No usable slot (server was down at the last refresh): one quick refresh before
    // refusing, unless one failed a moment ago. The scan is NOT posted after it: the
    // refresh may have moved the choice, so the user sees it first and taps again.
    if (!(st.listFails > 0 && millis() - st.listsAt < TAP_RECHECK_MS)) {
      showResult(st, "Scan", "Checking server...", false);
      refreshLists(st, true);
      if (st.curPrinter() && st.curSlot()) {
        showResult(st, "Server back", "check printer and slot,\ntap again", false);
        buzzPlay(st, BuzzPattern::TICK);
        st.tagGate.requireLift();  // a tag left on the reader must not post
        return;
      }
    }
    st.tagGate.requireLift();  // no repeat refusals from a held tag
    showResult(st, "Scan", "No slot", true);
    buzzPlay(st, BuzzPattern::ERROR);
    return;
  }
  // Copy: a refresh after this call must not pull the strings out from under us.
  PrinterEntry printer = *p;
  SlotEntry slot = *s;

  buzzPlay(st, BuzzPattern::TICK);
  showProgress(st, slot.label.c_str(), "Scanning...", -1);

  std::string payload = scanBody(uid.c_str(), printer.id, slot.label);
  String resp;
  uint32_t t0 = millis();
  int code = apiRequest(st, st.urls.scan, payload.c_str(), resp);
  Serial.printf("scan round trip %lu ms\n", millis() - t0);
  if (code <= 0) {
    char tlsErr[120] = "";
    int tlsCode = st.apiTls.lastError(tlsErr, sizeof(tlsErr));
    Serial.printf("POST failed: %d %s | mbedtls=%d %s | ip=%s | WiFi %s RSSI %d | heap %u\n", code,
                  HTTPClient::errorToString(code).c_str(), tlsCode, tlsErr,
                  WiFi.localIP().toString().c_str(),
                  WiFi.status() == WL_CONNECTED ? "up" : "DOWN", WiFi.RSSI(), ESP.getFreeHeap());
  } else {
    Serial.printf("POST %d: %s\n", code, resp.c_str());
  }

  ScanResult r = parseScanResult(code, resp.c_str());
  char head[48];
  snprintf(head, sizeof(head), "%s  %s", slot.label.c_str(), headline(r.status));
  switch (feedbackFor(r.status)) {
    case FB_OK: {
      const std::string& what = !r.filament.empty() ? r.filament : r.message;
      showResult(st, head, what.empty() ? "set" : what.c_str(), false);
      buzzPlay(st, BuzzPattern::OK);
      st.listsAt = millis() - LIST_REFRESH_MS + LIST_AFTER_SET_MS;  // re-read contents in ~5 s
      break;
    }
    case FB_QUEUED: {
      // Empty slot: the server holds the setting and applies it once the printer
      // reads the loaded filament. A success, just pending.
      char line1[48], line2[96];
      snprintf(line1, sizeof(line1), "Load into %s", slot.label.c_str());
      snprintf(line2, sizeof(line2), "%s\nwill set when loaded",
               !r.filament.empty() ? r.filament.c_str() : "filament");
      showResult(st, line1, line2, false, QUEUED_HOLD_MS);
      buzzPlay(st, BuzzPattern::QUEUED);
      break;
    }
    case FB_UNKNOWN:
      showResult(st, head, r.message.empty() ? headline(r.status) : r.message.c_str(), r.message.empty());
      buzzPlay(st, BuzzPattern::UNKNOWN);
      break;
    default:
      showResult(st, head, r.message.empty() ? headline(r.status) : r.message.c_str(), r.message.empty());
      buzzPlay(st, BuzzPattern::ERROR);
      break;
  }
}

void sendUnload(ReaderState& st) {
  const PrinterEntry* p = st.curPrinter();
  const SlotEntry* s = st.curSlot();
  if (WiFi.status() != WL_CONNECTED) {
    showResult(st, "Unload", "No WiFi", true);
    buzzPlay(st, BuzzPattern::ERROR);
    return;
  }
  if (!p || !s) {
    showResult(st, "Unload", "No slot", true);
    buzzPlay(st, BuzzPattern::ERROR);
    return;
  }
  if (!unloadOffered(s)) {          // the Hub refuses it; a list refresh may have changed it under an open menu
    showResult(st, "Unload", "Not for this slot", true);
    buzzPlay(st, BuzzPattern::ERROR);
    return;
  }
  PrinterEntry printer = *p;
  SlotEntry slot = *s;
  showProgress(st, slot.label.c_str(), "Unloading...", -1);
  std::string payload = unloadBody(printer.id, slot.label);
  String resp;
  int code = apiRequest(st, st.urls.unload, payload.c_str(), resp);
  ScanResult r = parseScanResult(code, resp.c_str());
  char head[48];
  snprintf(head, sizeof(head), "%s  %s", slot.label.c_str(), headline(r.status));
  if (r.status == SCAN_UNLOADED) {
    const std::string& what = !r.message.empty() ? r.message : r.filament;
    showResult(st, head, what.empty() ? "unloaded" : what.c_str(), false);
    buzzPlay(st, BuzzPattern::OK);
    st.listsAt = millis() - LIST_REFRESH_MS + LIST_AFTER_SET_MS;
  } else {
    showResult(st, head, r.message.empty() ? headline(r.status) : r.message.c_str(), r.message.empty());
    buzzPlay(st, BuzzPattern::ERROR);
  }
}

namespace {
// Clears the Hub's ota_now before the restart of a flashed image (otaCheck's beforeRestart hook).
void ackOtaCommand(ReaderState& st) {
  String ackResp;
  apiRequest(st, st.urls.configAck, R"({"cmd":"ota"})", ackResp, true);
}
}  // namespace

void syncRemoteConfig(ReaderState& st) {
  st.rcfgSyncAt = millis();
  if (WiFi.status() != WL_CONNECTED) return;
  String resp;
  if (apiRequest(st, st.urls.config, nullptr, resp, true) != 200) return;
  RemoteConfig next;
  if (!parseRemoteConfig(resp.c_str(), next, st.cfg.buzzerLow)) return;
  bool changed = next.configVersion != st.g_rcfg.configVersion;
  bool buzzerLowChanged = next.buzzerLow != st.g_rcfg.buzzerLow;
  st.g_rcfg = next;
  if (changed) {
    saveRemoteConfig(st.g_rcfg);
    Serial.printf("remote config v%lu applied\n", (unsigned long)st.g_rcfg.configVersion);
  }
  if (buzzerLowChanged) buzzIdle(st);
  bool autoOtaDue = st.g_rcfg.autoOta && st.updateReady &&
                    (!st.otaBackoffUntil || (int32_t)(millis() - st.otaBackoffUntil) >= 0);
  int rebootAck = 0;                // the status of the reboot ack, 0 = none sent
  if (st.g_rcfg.otaNow || autoOtaDue) {
    String ackResp;
    if (st.g_rcfg.rebootNow) {      // before the update: a successful update restarts on its own
      rebootAck = apiRequest(st, st.urls.configAck, R"({"cmd":"reboot"})", ackResp, true);
    }
    // One ack per attempt, sent after the outcome: right before the restart of a flashed image,
    // otherwise when otaCheck returns (failed or up to date). An ack that waits for the next boot
    // would never come after a rollback or an older build, and the reader would flash on every sync.
    otaCheck(st, ackOtaCommand);
    apiRequest(st, st.urls.configAck, R"({"cmd":"ota"})", ackResp, true);
    if (st.updateReady) {
      uint32_t nextTry = millis() + OTA_AUTO_BACKOFF_MS;
      st.otaBackoffUntil = nextTry ? nextTry : 1;
    } else {
      st.otaBackoffUntil = 0;
    }
  }
  if (st.g_rcfg.rebootNow) {
    if (!rebootAck) {
      String ackResp;
      rebootAck = apiRequest(st, st.urls.configAck, R"({"cmd":"reboot"})", ackResp, true);
    }
    if (!commandAckAccepted(rebootAck)) {   // still queued on the Hub: restart only once it is cleared, or it repeats every sync
      Serial.printf("reboot ack refused (%d): no restart\n", rebootAck);
      return;
    }
    Serial.println("remote reboot requested");
    Serial.flush();
    delay(200);
    ESP.restart();
  }
}
