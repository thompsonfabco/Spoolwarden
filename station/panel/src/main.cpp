// Intake station button panel (ESP32-C3 Super Mini). Thin I/O for intake_station.py over native USB serial.
//
// Serial 115200, one ASCII line per message:
//   PC -> panel   "?"                     -> "HELLO intake-panel <version> esp32c3"
//                 "L <hold> <discard>"    lamp modes: 0 off, 1 on, 2 flash, 3 three fast blinks then off,
//                                         4 rapid blink (3 only restarts the blinks when the mode changes to it)
//                 "D <row> [text]"        OLED text: row 0 the title (big), rows 1-4 the body; no text clears the
//                                         row. The bottom line is the panel's own: room air, always shown.
//                 "B <hz> <ms> [count]"   beep(s) on the buzzer (an active-low module: the pin idles HIGH), 60 ms apart
//                 "A <n>" + n raw bytes   speech for the speaker: unsigned 8-bit mono at 8 kHz (n 1-1024), each byte
//                                         a sample, 128 = silence. The PC streams it in real time; when it stops, the
//                                         output fades to silence over 50 ms (it never holds the last sample). On USB,
//                                         a block that gets no byte for 500 ms is given up: lines are read again.
//                 "V <percent>"           speaker volume 0-100 (50 until the station sends one)
//   panel -> PC   "HELLO intake-panel <version> esp32c3"   at boot and in answer to "?"
//                 "P H" / "P D"           the Hold / Discard button pressed: sent on release, if held under 800 ms
//                 "L H" / "L D"           the Hold / Discard button held down for 800 ms (then its release sends
//                                         nothing)
//                 H is the Hold (yellow) input and D the Discard (red) one as wired in PANEL.md. Both buttons report
//                 alike (since firmware 9), so the station can swap their roles for a panel wired the other way round
//                 (STATION_PANEL_SWAP) without a reflash; it swaps the "L" lamp modes to match.
//                 "AIR <C> <RH%|-> <hPa|->" room air every 10 s: a BME280, or a BMP280 + AHT20 board ("-": no such
//                                         sensor, e.g. RH on a lone BMP280)
//                 "TAG <hex>"             an NFC tag read by the PN532 on the I2C bus (since firmware 11): its UID in
//                                         lowercase hex, once per presentation (again only after no tag was seen for
//                                         1 s, or for a different tag)
//                 "NFC ok" / "NFC none"   whether a PN532 answers on the bus: sent after every HELLO and whenever that
//                                         changes (it is looked for every 5 s, so it can be plugged in later)
//                 "CFG WIFI <ssid hex> <password hex|->", "CFG LINK <address> <port> <fingerprint> <token>" and "CFG CLEAR":
//                         the Wi-Fi set-up (since firmware 14), over USB only. Each is answered "OK" once the whole line
//                         was understood and stored in NVS, else "ERR <reason>" (long hex ssid password address port
//                         fingerprint token cfg store). A line over 256 characters is answered "ERR long" and dropped, never
//                         cut short. Limits: name 1-32 bytes, password 8-63 bytes (or "-": an open network), address at
//                         most 64 characters, port 1-65535, fingerprint 64 hex digits (the station certificate's SHA-256),
//                         token 32 hex digits. The station's side is server/spoolwarden/station/panel_setup.py.
// The PC resends "L" every second; with no "L" for 5 s (station service stopped) the lamps go dark and the display
// says the station is offline ("Waiting for PC" before the first "L" since boot). The OLED (SSD1306 128x64, I2C
// 0x3C) shares the bus with the air sensor and the PN532
// (Elechouse NFC module V3 in I2C mode, 0x24; IRQ and RSTO unconnected, so no pin but SDA/SCL is touched for it). Line
// parsing, lamp and button timing, the byte rings, speech, beeps, the air sensor, the NFC exchange, the screen, the
// stored set-up and the Wi-Fi link live in lib/panel_core (host tests in test/); this file wires them to the pins.
//
// Pins follow the peripheral standard: I2C on 5/6 and the buzzer on 0 as on the reader; never the strapping pins
// 2, 8, 9 or the USB pair 18, 19. GPIO 20/21 are the C3's default UART, unused here (serial is native USB); the
// ROM's boot text on 21 is harmless, the amplifier stays silent with no I2S clock. Bluetooth stays off. Wi-Fi stays off
// until the set-up lines above stored a network and a station; then a link task (panel_net.h, the state machine in
// lib/panel_core/src/panel_link.h) joins the network, dials the station service over TLS, checks the station certificate's
// fingerprint against the stored one BEFORE sending anything, says "HELLO intake-panel <version> esp32c3 <token>" and then
// carries the same lines as USB, with "K" every 500 ms when it has nothing else to say. The panel is on one
// carrier at a time and USB wins: a line from the station on USB within the last 5 s keeps the Wi-Fi link closed.
// While the station is not there over Wi-Fi the display says "No Weigh Station service" and the Wi-Fi state, or
// "Wrong certificate" / "Set up again by USB" when the pin did not match.
#include <Arduino.h>
#include <ESP_I2S.h>
#include <Wire.h>
#include "panel_air.h"
#include "panel_beeper.h"
#include "panel_carrier.h"
#include "panel_cfg.h"
#include "panel_core.h"
#include "panel_link.h"
#include "panel_net.h"
#include "panel_nfc.h"
#include "panel_ring.h"
#include "panel_screen.h"
#include "panel_speech.h"
#include "panel_wire.h"

static const char *VERSION = "15";  // firmware number, sent in HELLO
static const uint8_t PIN_SDA = 5;            // I2C SDA (air sensor, OLED)
static const uint8_t PIN_SCL = 6;            // I2C SCL
static const uint8_t PIN_BUZZER = 0;         // buzzer module signal
static const uint8_t PIN_BTN_HOLD = 3;       // Hold (yellow) button to GND (internal pull-up)
static const uint8_t PIN_BTN_DISCARD = 4;    // Discard (red) button to GND
static const uint8_t PIN_LAMP_HOLD = 1;      // Hold lamp MOSFET gate (high = lit)
static const uint8_t PIN_LAMP_DISCARD = 7;   // Discard lamp MOSFET gate
static const uint8_t PIN_I2S_BCLK = 10;      // MAX98357 BCLK
static const uint8_t PIN_I2S_LRC = 20;       // MAX98357 LRC (word select)
static const uint8_t PIN_I2S_DIN = 21;       // MAX98357 DIN

static const uint32_t WATCHDOG_MS = 5000;  // without "L" the lamps go dark; a USB line keeps Wi-Fi closed this long
static const uint32_t SAMPLE_RATE = 8000;  // of the speech

// ---------- carriers: USB serial, or the Wi-Fi link's two byte rings; the panel talks on one at a time ----------
static panel::ByteRing<4096> netRx;   // the link task fills it (the station's bytes), loop() empties it
static panel::ByteRing<1024> netTx;   // loop() fills it (whole lines), the link task sends it
static panel::Link panelLink(netRx, netTx, VERSION);
static panel::Settings settings;      // the stored Wi-Fi set-up (loop()'s copy)
static bool usbActive = false;        // the station spoke on USB within the last WATCHDOG_MS: USB wins
enum Out : uint8_t { OUT_USB, OUT_NET };

static void sendTo(Out o, const char *line) {
  if (o == OUT_USB) { Serial.println(line); return; }
  uint8_t buf[panel::MAX_LINE + 1];
  size_t n = strlen(line);
  if (n > panel::MAX_LINE - 1) n = panel::MAX_LINE - 1;
  memcpy(buf, line, n);
  buf[n++] = '\n';
  netTx.push(buf, n);  // a full ring drops the line (the link is stuck; it ends within 5 s)
}
// The panel's own lines (buttons, air, tags, NFC state) go to the Wi-Fi link while it is up and USB is quiet, else to USB
// (where, with no host, they are dropped as before).
static void emit(const char *line) { sendTo(panelLink.up() && !usbActive ? OUT_NET : OUT_USB, line); }

// A lamp's pin and what it is doing.
struct Lamp {
  uint8_t pin;             // its MOSFET gate
  panel::LampState state;  // the mode from "L"
  void set(uint8_t mode) { state.set(mode, millis()); }
  void update(uint32_t now) { digitalWrite(pin, state.lit(now) ? HIGH : LOW); }
};

static panel::Beeper beeper;   // the beeps asked for
static bool beeping = false;   // the buzzer is sounding

// A button's pin, the letter it is sent as and its press timing.
struct Button {
  uint8_t pin;               // to GND: low is pressed
  char code;                 // 'H' or 'D'
  panel::ButtonTimer timer;  // "P" on a short press's release, "L" once held 800 ms
  void poll(uint32_t now, bool offline) {
    char kind = timer.poll(digitalRead(pin) == LOW, now);
    if (!kind) return;
    beeper.forPress(kind, offline, millis());
    const char line[] = {kind, ' ', code, 0};
    emit(line);
  }
};

// ---------- speaker: samples from the PC, played over I2S by a task above loop()'s ----------
// The MAX98357 takes 16-bit I2S with no master clock; each sample goes to both slots, so it plays whichever channel
// the board's SD wiring selects. loop() queues the samples and the speech task plays them. The task blocks in
// i2s.write() while the DMA buffers are full, which paces it at 8 kHz and leaves the rest of the time to loop().
static panel::Speech speech;        // the samples and the volume
static const uint32_t CHUNK = 64;   // frames per i2s.write(): 8 ms
static I2SClass i2s;                // the amplifier's bus

static void speechTask(void *) {
  static int16_t frames[CHUNK * 2];  // left, right
  for (;;) {
    speech.fill(frames, CHUNK);
    if (i2s.write((const uint8_t *)frames, sizeof frames) == 0) vTaskDelay(1);  // an I2S error: don't spin
  }
}

// ---------- the I2C bus and what is on it: room air, the NFC reader, the OLED ----------
static panelnet::WireBus bus;
static panelnet::WireOled oled(bus, PIN_SCL, PIN_SDA);
static panel::Air air(bus);
static panel::Nfc nfc(bus);
static panel::StationScreen screen(oled);

static Lamp hold{PIN_LAMP_HOLD}, discard{PIN_LAMP_DISCARD};  // the two lamps
static Button btnHold{PIN_BTN_HOLD, 'H'}, btnDiscard{PIN_BTN_DISCARD, 'D'};  // the two buttons
static panel::Heartbeat lampsFed;  // the last "L": without one for WATCHDOG_MS the lamps go dark
static panel::Heartbeat usbHeard;  // the last line on USB
static panel::Carrier usbIn;       // what is being read from USB
static panel::Carrier netIn;       // and from the Wi-Fi link

// "?" is answered on the carrier that asked: who we are, then whether there is an NFC reader.
static void hello(Out to) {
  char line[48];
  panel::helloLine(line, sizeof line, VERSION, nullptr);  // no token: that goes only in the link's own HELLO
  sendTo(to, line);
  sendTo(to, nfc.state());
}

// A CFG line: stored, then answered. False when the line is not one.
static bool takeSetupLine(const char *line) {
  panel::Settings next = settings;
  panel::CfgResult result = panel::cfgParse(line, next);
  if (!result.isCfg) return false;
  if (result.ok) {
    result.ok = panelnet::storeSettings(next);
    if (result.ok) {
      settings = next;
    } else {
      result.err = "store";
      panelnet::loadSettings(settings);  // what the flash holds now (the old set, or nothing after a half-done clear)
    }
    panelLink.configure(settings);
    if (result.ok && settings.configured()) panelnet::startLinkTask(panelLink);
  }
  char reply[24];
  panel::cfgReply(result.ok, result.err, reply, sizeof reply);
  sendTo(OUT_USB, reply);  // OK only now: the whole line was understood and stored
  return true;
}

static void obey(const char *line, Out from, panel::Carrier &in) {
  if (from == OUT_USB && takeSetupLine(line)) return;  // the set-up lines come over USB only
  panel::Command cmd;
  if (!panel::parseLine(line, cmd)) return;
  switch (cmd.kind) {
    case '?': hello(from); break;
    case 'L':
      hold.set(cmd.a);
      discard.set(cmd.b);
      lampsFed.mark(millis());
      screen.setOffline(false);
      break;
    case 'D': screen.setRow(cmd.a, cmd.text); break;
    case 'B': beeper.ask(cmd.a, cmd.b, cmd.c, millis()); break;
    case 'A': in.expectAudio(cmd.a, millis()); break;
    case 'V': speech.volume = cmd.a; break;
  }
}

// One byte from a carrier.
static void take(panel::Carrier &in, Out from, char c) {
  panel::Carrier::Event event = in.feed(c, millis());
  if (event == panel::Carrier::None) return;
  if (event == panel::Carrier::Audio) {
    speech.push((uint8_t)c);
    return;
  }
  if (from == OUT_USB) usbHeard.mark(millis());
  if (event == panel::Carrier::Line) obey(in.reader.buf, from, in);
  else sendTo(from, "ERR long");  // never truncated: said once, dropped whole
}

// The buzzer module is active-low (low-level trigger, transistor-switched): pin LOW is ON, so silence is the pin held
// HIGH (LOW would keep the transistor on with DC through the coil). A beep is a 50% square wave on the LEDC channel.
static void buzzerIdle() {
  ledcDetach(PIN_BUZZER);
  pinMode(PIN_BUZZER, OUTPUT);
  digitalWrite(PIN_BUZZER, HIGH);
}
static void buzzerTone(uint32_t hz) {
  ledcAttach(PIN_BUZZER, 2000, 10);  // the buzzer's own LEDC channel; ledcWriteTone() sets the pitch
  ledcWriteTone(PIN_BUZZER, hz);
}

void setup() {
  Serial.setRxBufferSize(2048);  // audio arrives at ~8 KB/s; covers a slow I2C read
  Serial.setTxTimeoutMs(0);      // no host reading: drop output instead of stalling loop()
  Serial.begin(115200);
  for (uint8_t p : {PIN_LAMP_HOLD, PIN_LAMP_DISCARD}) {
    pinMode(p, OUTPUT); digitalWrite(p, LOW);
  }
  pinMode(PIN_BTN_HOLD, INPUT_PULLUP);
  pinMode(PIN_BTN_DISCARD, INPUT_PULLUP);
  buzzerIdle();
  i2s.setPins(PIN_I2S_BCLK, PIN_I2S_LRC, PIN_I2S_DIN);
  bool audio = i2s.begin(I2S_MODE_STD, SAMPLE_RATE, I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO);
  // setup() runs in loopTask: one priority above it
  if (audio) xTaskCreate(speechTask, "speech", 3072, nullptr, uxTaskPriorityGet(nullptr) + 1, nullptr);
  Wire.begin(PIN_SDA, PIN_SCL);
  Wire.setClock(400000);  // a full OLED update stays short
  oled.setBusClock(400000);
  delay(50);
  nfc.lookAtBoot();  // up to 150 ms, so that the first NFC line is true
  Serial.println();
  hello(OUT_USB);
  if (!audio) Serial.println("I2S failed: no speech");
  // Wi-Fi settings stored by an earlier set-up: the link task starts the radio only when both lines are there
  if (panelnet::loadSettings(settings) && settings.configured()) {
    panelLink.configure(settings);
    panelnet::startLinkTask(panelLink);
  }
}

void loop() {
  while (Serial.available()) take(usbIn, OUT_USB, (char)Serial.read());
  usbIn.expire(millis());  // nothing is waiting: a station that stopped inside a speech block is given up on
  // the station's bytes over Wi-Fi, a bounded amount per pass so the buttons and lamps keep their timing
  uint8_t nb[64];
  for (int budget = 512, n; budget > 0 && (n = (int)netRx.pop(nb, sizeof nb)) > 0; budget -= n)
    for (int i = 0; i < n; i++) take(netIn, OUT_NET, (char)nb[i]);
  static bool wasUp = false;
  bool up = panelLink.up();
  if (up && !wasUp) emit(nfc.state());  // a new link: the station learns the reader's state (the HELLO was the link's own)
  if (!up && wasUp) { netIn = panel::Carrier(); netRx.clear(); }  // a dropped link: half a line or audio is not carried over
  wasUp = up;
  // read after the serial loop: obey() stamps lampsFed and LampState::since with millis(), and an earlier `now` could be
  // behind them, so the unsigned differences below would wrap to ~4.29e9
  uint32_t now = millis();
  usbActive = usbHeard.stillWithin(now, WATCHDOG_MS);
  panelLink.setUsbActive(usbActive);
  {
    panel::NetView v;
    v.configured = settings.configured();
    v.phase = usbActive ? panel::Phase::UsbWins : panelLink.phase();
    v.why = panelLink.why();
    v.wifiJoined = panelLink.wifiJoined();
    v.wifiStalled = panelLink.wifiStalled();
    v.wrongCert = panelLink.wrongCert();
    v.settings = &settings;
    panel::Screen scr;
    bool wifiWords = panel::netScreen(v, scr);
    screen.setWifi(wifiWords, scr);
  }
  if (lampsFed.heard && !lampsFed.within(now, WATCHDOG_MS)) {
    lampsFed.forget();
    hold.set(0);
    discard.set(0);
    screen.setOffline(true);
  }
  if (beeping && beeper.over(now)) { buzzerIdle(); beeping = false; }
  if (beeper.start(now)) { buzzerTone(beeper.hz); beeping = true; }
  btnHold.poll(now, screen.offline()); btnDiscard.poll(now, screen.offline());
  hold.update(now); discard.update(now);
  if (const char *line = air.poll(now)) emit(line);
  if (const char *line = nfc.poll(now)) emit(line);
  screen.poll(now, air.shown(), air.revision());
}
