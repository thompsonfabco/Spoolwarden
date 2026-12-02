// NVS Preferences persistence and USB serial provisioning (FK? / FK-SET).
#include "nvs_store.h"

#include <Arduino.h>
#include <Preferences.h>
#include <cstring>

#include "reader_config.h"

void loadSettings(ReaderState& st) {
  Preferences p;
  p.begin("fk-cfg", true);
  st.cfg.ssid       = p.getString("ssid", "").c_str();
  st.cfg.pass       = p.getString("pass", "").c_str();
  st.cfg.base       = p.getString("base", "").c_str();
  st.cfg.token      = p.getString("token", "").c_str();
  st.cfg.otaKey     = p.getString("ota_key", "").c_str();
  st.cfg.rootCa     = p.getString("root_ca", "").c_str();
  st.cfg.buzzerLow  = p.getBool("buzzer_low", COMPILED_BUZZER_LOW);
  st.cfg.hubIp      = p.getString("hub_ip", "").c_str();
  st.cfg.printer    = p.getString("printer", "").c_str();
  st.printerNew     = p.getBool("printer_new", false);
  std::string savedStamp = p.getString("src_stamp", "").c_str();
  p.end();

#ifdef HAVE_SECRETS
  // The compiled-in settings are adopted only when flash holds none, and persisted only after
  // esp_ota_mark_app_valid_cancel_rollback() (or on a non-pending-verify boot) so a bad OTA
  // build never writes its secrets.h over NVS before rolling back.
  reader::Settings compiled;
  compiled.ssid  = WIFI_SSID;
  compiled.pass  = WIFI_PASS;
  compiled.base  = READER_BASE;
  compiled.token = READER_TOKEN;
  compiled.otaKey = OTA_PUBKEY;
  if (compiled.otaKey.find("REPLACE-WITH") != std::string::npos) compiled.otaKey.clear();
#ifdef READER_ROOT_CA
  compiled.rootCa = READER_ROOT_CA;
#endif
  compiled.buzzerLow = COMPILED_BUZZER_LOW;
  compiled.hubIp = READER_HUB_IP;  // copied into flash like the rest, so an update built without secrets.h keeps it
  std::string stamp = reader::settingsStamp(compiled);
  if (reader::adoptCompiled(st.cfg, savedStamp, stamp)) {
    st.cfg = compiled;
    st.printerNew = false;
    st.pendingCompiledSave = true;
  }
#endif
  st.configured = !st.cfg.base.empty() && !st.cfg.token.empty() && !st.cfg.ssid.empty();
}

bool saveSettings(const reader::Settings& s) {
  Preferences p;
  if (!p.begin("fk-cfg", false)) return false;

  struct PrevStr  { const char* key; bool had; String val; };
  struct PrevBool { const char* key; bool had; bool val; };
  auto snapStr = [&](const char* k) -> PrevStr {
    bool had = p.isKey(k);
    return {k, had, had ? p.getString(k, "") : String()};
  };
  auto snapBool = [&](const char* k) -> PrevBool {
    bool had = p.isKey(k);
    return {k, had, had ? p.getBool(k, false) : false};
  };

  PrevStr prevStrs[] = {
    snapStr("ssid"), snapStr("pass"), snapStr("base"), snapStr("token"),
    snapStr("ota_key"), snapStr("root_ca"), snapStr("hub_ip"), snapStr("printer"),
  };
  PrevBool prevBools[] = {snapBool("buzzer_low"), snapBool("printer_new")};

  auto writeStr = [&](const char* k, const std::string& v) -> bool {
    if (v.empty()) return !p.isKey(k) || p.remove(k);
    return p.putString(k, v.c_str()) == v.size();
  };

  bool ok = writeStr("ssid", s.ssid) &&
            writeStr("pass", s.pass) &&
            writeStr("base", s.base) &&
            writeStr("token", s.token) &&
            writeStr("ota_key", s.otaKey) &&
            writeStr("root_ca", s.rootCa) &&
            p.putBool("buzzer_low", s.buzzerLow) == 1 &&
            writeStr("hub_ip", s.hubIp) &&
            writeStr("printer", s.printer) &&
            p.putBool("printer_new", !s.printer.empty()) == 1;

  if (!ok) {
    for (const auto& prev : prevStrs)  if (!prev.had) p.remove(prev.key);
    for (const auto& prev : prevBools) if (!prev.had) p.remove(prev.key);
    for (const auto& prev : prevStrs)  if (prev.had)  p.putString(prev.key, prev.val);
    for (const auto& prev : prevBools) if (prev.had)  p.putBool(prev.key, prev.val);
  }
  p.end();
  return ok;
}

void persistCompiledSettings(ReaderState& st) {
  if (!st.pendingCompiledSave) return;
  st.pendingCompiledSave = false;
  if (saveSettings(st.cfg)) {
    Preferences w;
    if (w.begin("fk-cfg", false)) {
      w.putString("src_stamp", reader::settingsStamp(st.cfg).c_str());
      w.end();
    }
  }
}

void loadRemoteConfig(ReaderState& st) {
  st.g_rcfg = reader::RemoteConfig{};
  st.g_rcfg.buzzerLow = st.cfg.buzzerLow;
  Preferences p;
  if (!p.begin("fk-rcfg", true)) return;
  st.g_rcfg.configVersion = p.getUInt("ver", 0);
  String dp = p.getString("def_printer", "");
  strncpy(st.g_rcfg.defaultPrinter, dp.c_str(), sizeof(st.g_rcfg.defaultPrinter) - 1);
  st.g_rcfg.defaultPrinter[sizeof(st.g_rcfg.defaultPrinter) - 1] = '\0';
  st.g_rcfg.buzzerEnabled  = p.getBool("buz_en", true);
  st.g_rcfg.buzzerLow      = p.getBool("buz_low", st.cfg.buzzerLow);
  st.g_rcfg.autoOta        = p.getBool("auto_ota", true);
  st.g_rcfg.dimAfterS      = p.getUShort("dim_s", 120);
  st.g_rcfg.offAfterS      = p.getUShort("off_s", 600);
  st.g_rcfg.scanCooldownMs = p.getUShort("cool_ms", 2500);
  st.g_rcfg.listRefreshS   = p.getUShort("list_s", 60);
  st.g_rcfg.otaCheckHours  = p.getUShort("ota_h", 24);
  st.g_rcfg.encoderInvert  = p.getBool("enc_inv", false);
  String hi = p.getString("hub_ip", "");
  strncpy(st.g_rcfg.hubIp, hi.c_str(), sizeof(st.g_rcfg.hubIp) - 1);
  st.g_rcfg.hubIp[sizeof(st.g_rcfg.hubIp) - 1] = '\0';
  p.end();
}

void saveRemoteConfig(const reader::RemoteConfig& c) {
  Preferences p;
  if (!p.begin("fk-rcfg", false)) return;
  p.putUInt("ver", c.configVersion);
  p.putString("def_printer", c.defaultPrinter);
  p.putBool("buz_en", c.buzzerEnabled);
  p.putBool("buz_low", c.buzzerLow);
  p.putBool("auto_ota", c.autoOta);
  p.putUShort("dim_s", c.dimAfterS);
  p.putUShort("off_s", c.offAfterS);
  p.putUShort("cool_ms", c.scanCooldownMs);
  p.putUShort("list_s", c.listRefreshS);
  p.putUShort("ota_h", c.otaCheckHours);
  p.putBool("enc_inv", c.encoderInvert);
  p.putString("hub_ip", c.hubIp);
  p.end();
}

void initSavedSelection(ReaderState& st) {
  st.prefs.begin("reader", false);
  st.savedPrinter = st.prefs.getString("printer", "").c_str();
  if (st.printerNew) {  // set up with a printer just now: start on it, the knob can change it later
    savePrinterChoice(st, reader::startPrinter(st.savedPrinter, st.cfg.printer, st.printerNew));
    Preferences w;
    if (w.begin("fk-cfg", false)) {
      w.putBool("printer_new", false);
      w.end();
    }
    st.printerNew = false;
  }
  st.savedLabel = st.prefs.getString("slot_label", "").c_str();
  if (st.prefs.isKey("slot")) st.prefs.remove("slot");  // the H2D-only firmware's slot index
}

void savePrinterChoice(ReaderState& st, const std::string& id) {
  if (id == st.savedPrinter) return;
  st.prefs.putString("printer", id.c_str());
  st.savedPrinter = id;
}

void saveSlotChoice(ReaderState& st, const std::string& label) {
  if (label == st.savedLabel) return;
  st.prefs.putString("slot_label", label.c_str());
  st.savedLabel = label;
}

void serialPoll(ReaderState& st) {
  std::string line, arg;
  while (Serial.available() > 0) {
    if (!st.serialLines.push((char)Serial.read(), line)) continue;
    switch (reader::command(line, arg)) {
      case reader::CMD_HELLO:
        Serial.println(reader::helloLine(FW_BUILD_NUM, st.configured,
                                         st.boot.wifiText(), st.boot.serverText()).c_str());
        break;
      case reader::CMD_SET: {
        reader::Settings s;
        std::string why;
        if (!reader::parseSettings(arg.c_str(), s, why)) {
          Serial.printf("FK-ERR %s\n", why.c_str());
          break;
        }
        if (!saveSettings(s)) {
          Serial.println("FK-ERR could not save the settings");
          break;
        }
        Serial.println("FK-OK");
        Serial.flush();
        delay(300);
        ESP.restart();
        break;
      }
      default:
        break;
    }
  }
}
