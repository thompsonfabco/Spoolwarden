// Signed OTA firmware updates and bootloader rollback confirmation.
#include "ota_updater.h"

#include <Arduino.h>
#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <Update.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <esp_ota_ops.h>
#include <mbedtls/base64.h>
#include <mbedtls/pk.h>
#include <mbedtls/sha256.h>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#include "buzzer.h"
#include "hub_client.h"
#include "nvs_store.h"
#include "oled_ui.h"
#include "ota_digest.h"
#include "reader_config.h"

// Core: don't auto-mark the app valid. extern "C": the core's weak default is C.
extern "C" bool verifyRollbackLater() { return true; }

namespace {

struct Manifest {
  int64_t build = 0;
  size_t  size  = 0;
  String  sha;
  String  sig;  // sig2 from manifest
};

bool fetchManifest(ReaderState& st, Manifest& m) {
  String resp;
  if (apiRequest(st, st.urls.manifest, nullptr, resp) != 200) return false;
  JsonDocument j;
  if (deserializeJson(j, resp)) return false;
  m.build = j["build"] | 0LL;
  m.size  = j["size"] | 0;
  m.sha   = (const char*)(j["sha256"] | "");
  m.sig   = (const char*)(j["sig2"] | "");
  return true;
}

bool httpsGet(ReaderState& st, HTTPClient& http, WiFiClientSecure& tls, const String& url) {
  tls.setCACert(st.rootCa());
  http.setTimeout(OTA_HTTP_TIMEOUT_MS);
  if (!http.begin(tls, url) || !hubConnect(st, tls, OTA_HTTP_TIMEOUT_MS)) return false;
  http.addHeader("X-Auth-Token", st.cfg.token.c_str());
  return http.GET() == 200;
}

void otaFail(ReaderState& st, const char* why) {
  Serial.printf("OTA failed: %s\n", why);
  showResult(st, "Update failed", why, false);
  buzzPlay(st, BuzzPattern::ERROR);
}

}  // namespace

// sig2 signs SHA-256("fk-reader-ota\x01" || image SHA-256 || build, 8 bytes big-endian);
// tools/ota_publish.py build_digest() makes the same bytes (otaSigPreimage, pinned by a test on both sides).
bool verifySig(const ReaderState& st, const uint8_t imgHash[32], int64_t build, const char* sigB64) {
  std::string pre = reader::otaSigPreimage(imgHash, build);
  uint8_t hash[32];
  mbedtls_sha256_context c;
  mbedtls_sha256_init(&c);
  mbedtls_sha256_starts(&c, 0);
  mbedtls_sha256_update(&c, (const uint8_t*)pre.data(), pre.size());
  mbedtls_sha256_finish(&c, hash);
  mbedtls_sha256_free(&c);

  uint8_t sig[80];
  size_t sigLen = 0;
  if (mbedtls_base64_decode(sig, sizeof(sig), &sigLen, (const uint8_t*)sigB64, strlen(sigB64)) != 0) {
    return false;
  }
  if (st.cfg.otaKey.empty()) return false;  // no key was set up: every update is refused
  mbedtls_pk_context pk;
  mbedtls_pk_init(&pk);
  bool ok = mbedtls_pk_parse_public_key(&pk, (const uint8_t*)st.cfg.otaKey.c_str(),
                                        st.cfg.otaKey.size() + 1) == 0 &&
            mbedtls_pk_verify(&pk, MBEDTLS_MD_SHA256, hash, 32, sig, sigLen) == 0;
  mbedtls_pk_free(&pk);
  return ok;
}

void checkForUpdate(ReaderState& st) {
  st.updCheckAt = millis();
  if (st.cfg.otaKey.empty()) { st.updateReady = false; return; }
  Manifest m;
  if (WiFi.status() == WL_CONNECTED && fetchManifest(st, m)) {
    st.updateReady = m.build > FW_BUILD_NUM;
    Serial.printf("update check: running %lld, server %lld%s\n",
                  (long long)FW_BUILD_NUM, (long long)m.build,
                  st.updateReady ? " -> UPDATE READY" : "");
  }
}

void otaCheck(ReaderState& st, void (*beforeRestart)(ReaderState&)) {
  if (st.cfg.otaKey.empty()) { otaFail(st, "no OTA key"); return; }
  if (WiFi.status() != WL_CONNECTED) { otaFail(st, "no WiFi"); return; }
  showProgress(st, "Firmware update", "checking...", -1);

  Manifest m;
  if (!fetchManifest(st, m)) { otaFail(st, "no manifest"); return; }
  int64_t build = m.build;
  size_t size = m.size;
  String shaHex = m.sha, sigB64 = m.sig;
  Serial.printf("OTA: running build %lld, server build %lld (%u bytes)\n",
                (long long)FW_BUILD_NUM, (long long)build, (unsigned)size);
  st.apiTls.stop();  // free the kept-alive TLS session's heap for the download
  if (build <= FW_BUILD_NUM) {
    st.updateReady = false;
    char l[40];
    snprintf(l, sizeof(l), "up to date\nbuild %lld", (long long)FW_BUILD_NUM);
    showResult(st, "Firmware update", l, false);
    buzzPlay(st, BuzzPattern::OK);
    return;
  }
  if (!size || shaHex.length() != 64 || !sigB64.length()) { otaFail(st, "bad manifest"); return; }
  if (!Update.begin(size)) { otaFail(st, "too big / no slot"); return; }

  WiFiClientSecure tls;
  HTTPClient http;
  if (!httpsGet(st, http, tls, st.urls.bin) || (size_t)http.getSize() != size) {
    http.end();
    Update.abort();
    otaFail(st, "download");
    return;
  }
  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  mbedtls_sha256_starts(&sha, 0);
  WiFiClient* s = http.getStreamPtr();
  std::vector<uint8_t> buf(OTA_CHUNK_SIZE);
  size_t got = 0;
  int lastPct = -1;
  uint32_t lastData = millis();
  while (got < size) {
    size_t avail = s->available();
    if (!avail) {
      if (!http.connected() || millis() - lastData > OTA_STREAM_IDLE_MS) break;
      delay(2);
      continue;
    }
    int n = s->readBytes(buf.data(), min(avail, min(buf.size(), size - got)));
    if (n <= 0) continue;
    lastData = millis();
    mbedtls_sha256_update(&sha, buf.data(), n);
    if (Update.write(buf.data(), n) != (size_t)n) break;
    got += n;
    int pct = got * 100 / size;
    if (pct != lastPct) {
      lastPct = pct;
      char l[32];
      snprintf(l, sizeof(l), "downloading %d%%", pct);
      showProgress(st, "Firmware update", l, pct);
    }
  }
  http.end();
  uint8_t hash[32];
  mbedtls_sha256_finish(&sha, hash);
  mbedtls_sha256_free(&sha);
  if (got != size) { Update.abort(); otaFail(st, "download cut"); return; }

  char hex[65];
  for (int i = 0; i < 32; i++) sprintf(hex + 2 * i, "%02x", hash[i]);
  if (!shaHex.equalsIgnoreCase(hex)) { Update.abort(); otaFail(st, "hash mismatch"); return; }
  if (!verifySig(st, hash, build, sigB64.c_str())) { Update.abort(); otaFail(st, "bad signature"); return; }
  if (!Update.end(true)) { otaFail(st, Update.errorString()); return; }

  showProgress(st, "Firmware update", "installed\nrestarting...", 100);
  buzzPlay(st, BuzzPattern::OK);
  if (beforeRestart) beforeRestart(st);
  // Reboot only now, with no I2C transfer in flight, so the PN532 isn't left
  // holding SCL (it has no reset line we can drive).
  delay(500);
  ESP.restart();
}

void confirmOtaImage(ReaderState& st) {
  const esp_partition_t* run = esp_ota_get_running_partition();
  esp_ota_img_states_t stOta;
  if (esp_ota_get_state_partition(run, &stOta) != ESP_OK) stOta = ESP_OTA_IMG_UNDEFINED;
  Serial.printf("running %s, OTA state %d\n", run->label, (int)stOta);
  if (stOta != ESP_OTA_IMG_PENDING_VERIFY) {
    persistCompiledSettings(st);
    return;
  }
  bool ok = false;
  showProgress(st, "Firmware update", "checking update...", -1);
  // A slow router or a server restarting right now must not roll back a healthy build:
  // keep trying for CONFIRM_WINDOW_MS (the bootloader's rollback is the fallback after that).
#ifndef OTA_TEST_FAIL_HEALTH  // rollback drill: PLATFORMIO_BUILD_FLAGS=-DOTA_TEST_FAIL_HEALTH
  for (uint32_t t0 = millis(); !ok && millis() - t0 < CONFIRM_WINDOW_MS;) {
    if (WiFi.status() == WL_CONNECTED) {
      String resp;
      ok = apiRequest(st, st.urls.healthz, nullptr, resp) == 200;
    }
    if (!ok) delay(CONFIRM_RETRY_MS);
  }
#endif
  if (ok) {
    esp_ota_mark_app_valid_cancel_rollback();
    persistCompiledSettings(st);
    Serial.printf("OTA image build %lld confirmed\n", (long long)FW_BUILD_NUM);
  } else {
    Serial.println("OTA image failed its health check -> rolling back");
    showProgress(st, "Firmware update", "new build failed\nrolling back...", -1);
    buzzPlay(st, BuzzPattern::ERROR);
    delay(1500);
    esp_ota_mark_app_invalid_rollback_and_reboot();
  }
}
