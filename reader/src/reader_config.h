// Hardware wiring, display geometry, timing budgets, and OTA constants for the
// Spoolwarden ESP32-C3 NFC tag reader.
#pragma once

#include <cstdint>

#if __has_include("secrets.h")
#include "secrets.h"  // optional: a build with settings compiled in (copied into flash; see nvs_store.cpp)
#define HAVE_SECRETS 1
#endif
#ifndef READER_HUB_IP
#define READER_HUB_IP ""
#endif

// Defined in main.cpp from generated fw_build.h so only one TU recompiles when FW_BUILD changes.
extern const int64_t FW_BUILD_NUM;

// Root CA to validate the server cert. Default: ISRG Root X1 (Let's Encrypt
// chain); the settings' root_ca (or READER_ROOT_CA in secrets.h) for a server with another CA.
#ifdef READER_ROOT_CA
static const char* const DEFAULT_ROOT_CA = READER_ROOT_CA;
#else
static const char* const DEFAULT_ROOT_CA = R"CERT(-----BEGIN CERTIFICATE-----
MIIFazCCA1OgAwIBAgIRAIIQz7DSQONZRGPgu2OCiwAwDQYJKoZIhvcNAQELBQAw
TzELMAkGA1UEBhMCVVMxKTAnBgNVBAoTIEludGVybmV0IFNlY3VyaXR5IFJlc2Vh
cmNoIEdyb3VwMRUwEwYDVQQDEwxJU1JHIFJvb3QgWDEwHhcNMTUwNjA0MTEwNDM4
WhcNMzUwNjA0MTEwNDM4WjBPMQswCQYDVQQGEwJVUzEpMCcGA1UEChMgSW50ZXJu
ZXQgU2VjdXJpdHkgUmVzZWFyY2ggR3JvdXAxFTATBgNVBAMTDElTUkcgUm9vdCBY
MTCCAiIwDQYJKoZIhvcNAQEBBQADggIPADCCAgoCggIBAK3oJHP0FDfzm54rVygc
h77ct984kIxuPOZXoHj3dcKi/vVqbvYATyjb3miGbESTtrFj/RQSa78f0uoxmyF+
0TM8ukj13Xnfs7j/EvEhmkvBioZxaUpmZmyPfjxwv60pIgbz5MDmgK7iS4+3mX6U
A5/TR5d8mUgjU+g4rk8Kb4Mu0UlXjIB0ttov0DiNewNwIRt18jA8+o+u3dpjq+sW
T8KOEUt+zwvo/7V3LvSye0rgTBIlDHCNAymg4VMk7BPZ7hm/ELNKjD+Jo2FR3qyH
B5T0Y3HsLuJvW5iB4YlcNHlsdu87kGJ55tukmi8mxdAQ4Q7e2RCOFvu396j3x+UC
B5iPNgiV5+I3lg02dZ77DnKxHZu8A/lJBdiB3QW0KtZB6awBdpUKD9jf1b0SHzUv
KBds0pjBqAlkd25HN7rOrFleaJ1/ctaJxQZBKT5ZPt0m9STJEadao0xAH0ahmbWn
OlFuhjuefXKnEgV4We0+UXgVCwOPjdAvBbI+e0ocS3MFEvzG6uBQE3xDk3SzynTn
jh8BCNAw1FtxNrQHusEwMFxIt4I7mKZ9YIqioymCzLq9gwQbooMDQaHWBfEbwrbw
qHyGO0aoSCqI3Haadr8faqU9GY/rOPNk3sgrDQoo//fb4hVC1CLQJ13hef4Y53CI
rU7m2Ys6xt0nUW7/vGT1M0NPAgMBAAGjQjBAMA4GA1UdDwEB/wQEAwIBBjAPBgNV
HRMBAf8EBTADAQH/MB0GA1UdDgQWBBR5tFnme7bl5AFzgAiIyBpY9umbbjANBgkq
hkiG9w0BAQsFAAOCAgEAVR9YqbyyqFDQDLHYGmkgJykIrGF1XIpu+ILlaS/V9lZL
ubhzEFnTIZd+50xx+7LSYK05qAvqFyFWhfFQDlnrzuBZ6brJFe+GnY+EgPbk6ZGQ
3BebYhtF8GaV0nxvwuo77x/Py9auJ/GpsMiu/X1+mvoiBOv/2X/qkSsisRcOj/KK
NFtY2PwByVS5uCbMiogziUwthDyC3+6WVwW6LLv3xLfHTjuCvjHIInNzktHCgKQ5
ORAzI4JMPJ+GslWYHb4phowim57iaztXOoJwTdwJx4nLCgdNbOhdjsnvzqvHu7Ur
TkXWStAmzOVyyghqpZXjFaH3pO3JLF+l+/+sKAIuvtd7u+Nxe5AW0wdeRlN8NwdC
jNPElpzVmbUq4JUagEiuTDkHzsxHpFKVK7q4+63SM1N95R1NbdWhscdCb+ZAJzVc
oyi3B43njTOQ5yOf+1CceWxG1bQVs5ZufpsMljq4Ui0/1lvh+wjChP4kqKOJ2qxq
4RgqsahDYVvTH9w7jXbyLeiNdd8XM2w9U/t7y0Ff/9yi0GE44Za4rF2LN9d11TPA
mRGunUHBcnWEvgJBQl9nJEiU0Zsnvgc/ubhPgXRR4Xq37Z0j4r7g1SgEEzwxA57d
emyPxgcYxn/eR44/KJ4EBs+lVDR3veyJm+kXQ99b21/+jh5Xos1AnX5iItreGCc=
-----END CERTIFICATE-----
)CERT";
#endif

// --- Pin map: ESP32-C3 Super Mini. Only GPIO0-10,20,21 are broken out; avoid
//     GPIO8 (onboard LED + strap) and GPIO9 (BOOT button + strap). USB pins
//     18/19 and flash pins 12-17 are not on the header. ---

// --- I2C bus (PN532 + OLED share it) ---
static constexpr int PIN_SDA = 5;
static constexpr int PIN_SCL = 6;
static constexpr uint32_t I2C_SCL_STUCK_WAIT_MS = 500;

// --- PN532 control pins: LEAVE THESE UNCONNECTED. The library's constructor
//     wants pin numbers, but over I2C it polls readiness on the bus (IRQ unused),
//     and the header's RSTO is the PN532's reset *output* (the real input, RSTPDN,
//     is tied high on-board). Wiring them on the red V3 board jammed the bus
//     (SCL held low, error 263). These GPIOs just stay unwired. ---
static constexpr int PN532_IRQ   = 7;
static constexpr int PN532_RESET = 10;
static constexpr uint16_t NFC_POLL_TIMEOUT_MS = 80;

// --- OLED ---
static constexpr int OLED_ADDR = 0x3C;
static constexpr int OLED_W    = 128;
static constexpr int OLED_H    = 64;
static constexpr int OLED_COLS = OLED_W / 6;  // 21 columns at text size 1

// --- Rotary encoder (KY-040 style: CLK/DT quadrature + SW push).
//     Rotate = change slot; press = Actions menu (Spool info, Re-send last tag,
//     Unload slot, Status, Update FW); hold 1 s = printer list; hold 4 s = OTA check.
//     If rotation feels reversed, swap CLK and DT. ---
static constexpr int  PIN_ENC_CLK    = 3;
static constexpr int  PIN_ENC_DT     = 4;
static constexpr int  PIN_ENC_SW     = 1;
// Push switch wiring: true = switch between GPIO1 and 3V3 (this build; internal
// pull-down, pressed = HIGH). false = switch to GND (internal pull-up, pressed = LOW).
static constexpr bool ENC_SW_TO_VCC  = true;

// --- Buzzer (on a PWM-capable pin) ---
//     Bare buzzer (the default, high-triggered): a magnetic buzzer switched by an
//     N-channel MOSFET such as a BS170, pin HIGH = on, so the pin idles LOW. A
//     reader built with a buzzer with a driver board (the 3-pin GND, I/O, VCC
//     module, PNP driver) is low-triggered: the settings' buzzer_low
//     (`reader setup --buzzer low`). A build from a secrets.h without
//     READER_BUZZER_ACTIVE_LOW predates the setting, and those readers were all
//     built with that module, so it means low.
static constexpr int PIN_BUZZER = 0;
#if defined(READER_BUZZER_ACTIVE_LOW)
static constexpr bool COMPILED_BUZZER_LOW = READER_BUZZER_ACTIVE_LOW;
#elif defined(HAVE_SECRETS)
static constexpr bool COMPILED_BUZZER_LOW = true;
#else
static constexpr bool COMPILED_BUZZER_LOW = false;
#endif
static constexpr uint8_t  BUZZER_LEDC_BITS  = 10;   // 10-bit keeps the divider legal down to ~300 Hz
static constexpr uint32_t BUZZER_DUTY_50PCT = 512;  // 50% square wave (polarity-agnostic)

// --- UI & polling timing ---
// Knob idle time before the slot choice is saved to NVS (avoids flash wear on fast turns).
static constexpr uint32_t SETTLE_MS         = 600;
// Re-scan guard: ignore the same tag if re-read within this window.
static constexpr uint32_t SCAN_COOLDOWN_MS  = 2500;
// How long a result stays on screen before reverting to the slot picker.
static constexpr uint32_t RESULT_HOLD_MS    = 4000;
// Longer hold for multi-line Spool info / Status screens (dismissible by press/turn).
static constexpr uint32_t INFO_HOLD_MS      = 12000;
// "Load filament" (queued) prompt stays up longer — you're walking to the AMS.
static constexpr uint32_t QUEUED_HOLD_MS    = 15000;
// Printer + slot lists: refreshed at boot, every LIST_REFRESH_MS while the screen
// is lit (backing off from 10 s to 60 s while the server is down), and LIST_AFTER_SET_MS after a set.
static constexpr uint32_t LIST_REFRESH_MS   = 60000;
static constexpr uint32_t LIST_AFTER_SET_MS = 5000;
// A tap does not re-check when the last refresh failed less than this ago.
static constexpr uint32_t TAP_RECHECK_MS    = 5000;
// Long labels/names scroll one column per MARQUEE_STEP_MS.
static constexpr uint32_t MARQUEE_STEP_MS   = 350;
// OLED burn-in protection defaults (overridden by RemoteConfig).
static constexpr uint32_t DIM_AFTER_MS      = 2UL * 60 * 1000;
static constexpr uint32_t OFF_AFTER_MS      = 10UL * 60 * 1000;

// --- Wi-Fi / HTTPS / OTA budgets ---
static constexpr uint32_t WIFI_CONNECT_TIMEOUT_MS = 15000;
static constexpr uint32_t API_READ_TIMEOUT_MS     = 12000;
static constexpr uint32_t API_CONNECT_TIMEOUT_MS  = 10000;
static constexpr uint32_t OTA_HTTP_TIMEOUT_MS     = 15000;
static constexpr uint32_t OTA_STREAM_IDLE_MS      = 15000;
static constexpr size_t   OTA_CHUNK_SIZE          = 2048;
static constexpr uint32_t UPD_CHECK_MS            = 24UL * 3600 * 1000;
static constexpr uint32_t OTA_AUTO_BACKOFF_MS     = 15UL * 60 * 1000;
// New OTA image: keep trying /healthz for CONFIRM_WINDOW_MS so a slow router or
// restarting server does not trigger a spurious bootloader rollback.
static constexpr uint32_t CONFIRM_WINDOW_MS       = 60000;
static constexpr uint32_t CONFIRM_RETRY_MS        = 2000;
