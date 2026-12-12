// J13 PN532. Share the USB/Wi-Fi C3 panel's tested frame codec and tag gate.
#include "board.h"
#include "../../panel/lib/panel_core/src/pn532.h"

#include <atomic>
#include "driver/i2c_master.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

namespace {
i2c_master_dev_handle_t reader;
std::atomic<bool> online{false}, ambiguous{false};
void (*emit_uid)(const uint8_t *, size_t);
constexpr unsigned poll_ms = 150;

uint32_t now_ms()
{
    return static_cast<uint32_t>(esp_timer_get_time() / 1000);
}

void wait_ms(unsigned ms)
{
    vTaskDelay(pdMS_TO_TICKS(ms) + 1);
}

// Each transfer holds the bus separately. No lock is held while waiting for
// the next phase. No IRQ, reset pin, scan of unrelated addresses or bus reset.
bool receive_ready(uint8_t *data, size_t len, unsigned timeout_ms)
{
    const uint32_t start = now_ms();
    do {
        wait_ms(5);
        if (i2c_master_receive(reader, data, len, 20) == ESP_OK && pn532Ready(data)) {
            return true;
        }
    } while (now_ms() - start < timeout_ms);
    return false;
}

template<size_t N>
const uint8_t *exchange(const uint8_t (&command)[N], uint8_t (&reply)[96], uint8_t &length)
{
    static_assert(N <= 8);
    uint8_t frame[16], ack[7];
    const auto size = pn532Frame(frame, command, N);
    if (i2c_master_transmit(reader, frame, size, 20) != ESP_OK) {
        wait_ms(8);  // The PN532 can briefly NACK a write just after a reply.
        if (i2c_master_transmit(reader, frame, size, 20) != ESP_OK) return nullptr;
    }
    if (!receive_ready(ack, sizeof ack, 100) || !pn532IsAck(ack)) return nullptr;
    if (!receive_ready(reply, sizeof reply, 200)) return nullptr;
    // Do not accept clipped frames without a verified data checksum.
    auto answer = pn532Answer(reply, sizeof reply - 1, command[0] + 1, length);
    if (!answer || reply[reply[4] + 7] != 0) return nullptr;  // postamble
    return answer;
}

void poll(void *)
{
    constexpr uint8_t sam[] = {0x14, 0x01, 0x00, 0x01};
    constexpr uint8_t retries[] = {0x32, 0x05, 0xff, 0x01, 0x00};
    constexpr uint8_t list[] = {0x4a, 0x02, 0x00};  // up to two Type A targets
    constexpr uint8_t cancel[] = {0, 0, 0xff, 0, 0xff, 0};
    uint8_t reply[96], size = 0;
    TagGate gate;
    bool empty = false;
    uint32_t empty_since = 0;
    unsigned errors = 0;
    for (;;) {
        if (!online.load()) {
            if (exchange(sam, reply, size) && exchange(retries, reply, size)) {
                online.store(true);
                errors = 0;
            } else {
                i2c_master_transmit(reader, cancel, sizeof cancel, 20);
                wait_ms(5000);
                continue;
            }
        }

        const uint32_t start = now_ms();
        const auto *data = exchange(list, reply, size);
        uint8_t uid[10] = {}, len = 0;
        if (!data || !size || data[0] > 2 ||
            (data[0] == 1 && (!pn532Uid(data, size, uid, len) ||
                              (len != 4 && len != 7 && len != 10)))) {
            i2c_master_transmit(reader, cancel, sizeof cancel, 20);
            empty = false; // Loss of the reader does not prove tag removal.
            if (++errors >= 3) {
                ambiguous.store(false);
                online.store(false);
                wait_ms(5000);
            }
        } else {
            errors = 0;
            ambiguous.store(data[0] == 2);
            if (data[0] == 0) {
                if (!empty) empty_since = now_ms();
                empty = true;
                if (now_ms() - empty_since >= 1000) gate.any = false;
            } else {
                empty = false;
                // Only an observed empty interval can rearm the same tag.
                if (data[0] == 1 && gate.report(uid, len, now_ms(), UINT32_MAX)) {
                    emit_uid(uid, len);
                }
            }
        }
        const uint32_t elapsed = now_ms() - start;
        wait_ms(elapsed < poll_ms ? poll_ms - elapsed : 5);
    }
}
}  // namespace

void board_nfc_start(void (*on_uid)(const uint8_t *, size_t))
{
    if (!on_uid || reader) return;
    i2c_master_bus_handle_t bus;
    i2c_device_config_t config = {};
    config.dev_addr_length = I2C_ADDR_BIT_LEN_7;
    config.device_address = PN532_ADDR;
    config.scl_speed_hz = 100000;
    if (i2c_master_get_bus_handle(0, &bus) != ESP_OK ||
        i2c_master_bus_add_device(bus, &config, &reader) != ESP_OK) {
        ESP_LOGE("pn532", "Cannot attach reader to the board bus");
        return;
    }
    emit_uid = on_uid;
    if (xTaskCreate(poll, "pn532", 4096, nullptr, 3, nullptr) != pdPASS) {
        i2c_master_bus_rm_device(reader);
        reader = nullptr;
        ESP_LOGE("pn532", "Cannot start reader task");
    }
}

bool board_nfc_online(void)
{
    return online.load();
}

bool board_nfc_ambiguous(void)
{
    return ambiguous.load();
}
