// Only an explicit idle, power-confirmed action may enter update_install.
// The paired Hub transports packages. Its token is not an update signing key.
#include "update.h"
#include "update_policy.h"
#include "net.h"
#include "net_policy.h"
#include "protocol.h"

#include <stdio.h>
#include <string.h>
#include "esp_app_desc.h"
#include "esp_app_format.h"
#include "esp_chip_info.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "psa/crypto.h"
#include "sdkconfig.h"

#ifndef CONFIG_WS_OTA_PUBLIC_KEY
#define CONFIG_WS_OTA_PUBLIC_KEY ""
#endif
#ifdef CONFIG_WS_USB_BENCH
#define USB_MODE "usb-bench"
#else
#define USB_MODE "standard"
#endif

#define STR1(n) #n
#define STR(n) STR1(n)
#define PROFILE "sw-ota-v1|" WS_BOARD "|" OTA_PROJECT "|unstable|esp32p4|" \
    STR(CONFIG_ESP32P4_REV_MIN_FULL) "|" STR(CONFIG_ESP32P4_REV_MAX_FULL) "|" USB_MODE
#define ROOT WS_BASE "/update/"

// Bind the candidate binary to this board, silicon range, USB safety setting
// and public key. The signer and the running application both check it.
static const char marker[] = "SW-OTA:" PROFILE "|" CONFIG_WS_OTA_PUBLIC_KEY;
static const char *const TAG = "update";

static bool unhex(const char *s, uint8_t *dest, size_t size)
{
    static const char digits[] = "0123456789abcdef";
    if (strlen(s) != size * 2) return false;
    for (size_t i = 0; i < size; i++) {
        const char *hi = strchr(digits, s[2*i]), *lo = strchr(digits, s[2*i+1]);
        if (!hi || !lo) return false;
        dest[i] = ((hi - digits) << 4) | (lo - digits);
    }
    return true;
}

static bool verified(const char *text, const char *signature)
{
    uint8_t pubkey[65], raw[64];
    if (!text || !signature || strlen(text) > OTA_MANIFEST_MAX ||
        !unhex(CONFIG_WS_OTA_PUBLIC_KEY, pubkey, sizeof(pubkey)) || pubkey[0] != 4 ||
        !unhex(signature, raw, sizeof(raw))) return false;

    const psa_algorithm_t alg = PSA_ALG_ECDSA(PSA_ALG_SHA_256);
    psa_key_attributes_t attrs = PSA_KEY_ATTRIBUTES_INIT;
    psa_set_key_type(&attrs, PSA_KEY_TYPE_ECC_PUBLIC_KEY(PSA_ECC_FAMILY_SECP_R1));
    psa_set_key_bits(&attrs, 256);
    psa_set_key_algorithm(&attrs, alg);
    psa_set_key_usage_flags(&attrs, PSA_KEY_USAGE_VERIFY_MESSAGE);
    mbedtls_svc_key_id_t key = MBEDTLS_SVC_KEY_ID_INIT;
    psa_status_t rc = psa_import_key(&attrs, pubkey, sizeof(pubkey), &key);
    psa_reset_key_attributes(&attrs);
    if (rc != PSA_SUCCESS) return false;
    rc = psa_verify_message(key, alg, (const uint8_t *)text, strlen(text), raw, sizeof(raw));
    return psa_destroy_key(key) == PSA_SUCCESS && rc == PSA_SUCCESS;
}

static const char *fetch_offer(ota_offer_t *offer)
{
    char response[768];
    int status = net_json("GET", ROOT "manifest.json", NULL, response, sizeof(response));
    if (status == 204) return "No update available";
    if (status != 200) return "Update feed unavailable";
    // Exactly three ASCII string fields. Reject escapes, nested objects and
    // arrays before handing input to the recursive JSON reader.
    const char *first = strchr(response, '{');
    if (!first || strpbrk(first + 1, "[{\\") || strchr(response, '[')) return "Invalid update response";
    cJSON *body = cJSON_ParseWithOpts(response, NULL, true);
    const char *error = "Invalid update signature";
    if (cJSON_IsObject(body) && cJSON_GetArraySize(body) == 3) {
        const char *text = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(body, "manifest"));
        const char *sig = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(body, "signature"));
        const char *hub = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(body, "hub_version"));
        if (hub && verified(text, sig)) {
            char radio[32];
            const esp_app_desc_t *app = esp_app_get_description();
            if (!net_radio_version(radio)) {
                error = "Cannot verify C6 version";
            } else if (strncmp(app->project_name, OTA_PROJECT, sizeof(app->project_name)) ||
                       !memchr(app->version, 0, sizeof(app->version)) ||
                       !ota_validate(text, PROFILE, app->version, hub, radio, offer)) {
                error = "Incompatible or older firmware";
            } else {
                error = NULL;
            }
        }
    }
    cJSON_Delete(body);
    return error;
}

typedef struct {
    uint8_t *data;
    size_t size, used;
} download_t;

static bool collect(const void *data, size_t length, void *ctx)
{
    download_t *download = ctx;
    if (length > download->size - download->used) return false;
    memcpy(download->data + download->used, data, length);
    download->used += length;
    return true;
}

static bool digest_matches(const ota_offer_t *offer, const uint8_t *data)
{
    uint8_t digest[32];
    char hex[65];
    if (!net_hash(data, offer->size, digest)) return false;
    net_hex(digest, hex);
    return !strcmp(offer->sha256, hex);
}

static bool compatible_image(const ota_offer_t *offer, const uint8_t *data)
{
    esp_image_header_t hdr;
    esp_app_desc_t desc;
    size_t offset = sizeof(hdr) + sizeof(esp_image_segment_header_t);
    if (offer->size < offset + sizeof(desc)) return false;
    memcpy(&hdr, data, sizeof(hdr));
    memcpy(&desc, data + offset, sizeof(desc));
    if (hdr.magic != ESP_IMAGE_HEADER_MAGIC || hdr.chip_id != ESP_CHIP_ID_ESP32P4 ||
        hdr.min_chip_rev_full != CONFIG_ESP32P4_REV_MIN_FULL ||
        hdr.max_chip_rev_full != CONFIG_ESP32P4_REV_MAX_FULL ||
        desc.magic_word != ESP_APP_DESC_MAGIC_WORD ||
        strncmp(desc.project_name, OTA_PROJECT, sizeof(desc.project_name)) ||
        strncmp(desc.version, offer->version, sizeof(desc.version))) return false;
    return memmem(data, offer->size, marker, sizeof(marker)) != NULL;
}

static const char *install(const esp_partition_t *slot, const ota_offer_t *offer, uint8_t *data)
{
    char path[sizeof(ROOT "images/.bin") + 64];
    snprintf(path, sizeof(path), ROOT "images/%s.bin", offer->sha256);
    download_t download = { .data = data, .size = offer->size };
    int status = net_request("GET", path, NULL, NULL, 0, NULL, collect, &download, offer->size);
    if (status != 200 || download.used != offer->size) return "Update transfer failed";
    if (!digest_matches(offer, data) || !compatible_image(offer, data))
        return "Update image rejected";

    // PSRAM staging protects the previous slot on a failed transfer. Use
    // internal memory during flash operations on the shared SPI bus.
    const size_t chunk = 4096;
    uint8_t *buf = heap_caps_malloc(chunk, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    if (!buf) return "No memory for update";
    const char *error = "Update write failed";
    esp_ota_handle_t handle;
    if (esp_ota_begin(slot, OTA_WITH_SEQUENTIAL_WRITES, &handle) != ESP_OK) goto done;
    for (size_t i = 0; i < offer->size; i += chunk) {
        size_t n = offer->size - i;
        if (n > chunk) n = chunk;
        memcpy(buf, data + i, n);
        if (esp_ota_write(handle, buf, n) != ESP_OK) {
            esp_ota_abort(handle);
            goto done;
        }
        vTaskDelay(1);
    }
    error = "Update verification failed";
    if (esp_ota_end(handle) != ESP_OK) goto done;
    for (size_t i = 0; i < offer->size; i += chunk) {
        size_t n = offer->size - i;
        if (n > chunk) n = chunk;
        if (esp_partition_read(slot, i, buf, n) != ESP_OK) goto done;
        memcpy(data + i, buf, n);
    }
    if (!digest_matches(offer, data)) goto done;
    error = esp_ota_set_boot_partition(slot) == ESP_OK ? NULL : "Cannot select new boot slot";
done:
    heap_caps_free(buf);
    return error;
}

const char *update_install(void)
{
    if (!CONFIG_WS_OTA_PUBLIC_KEY[0]) return "OTA disabled. No verification key";
    if (!net_paired() || !net_online()) return "Connect to a paired Hub";
    esp_chip_info_t chip;
    esp_chip_info(&chip);
    const esp_partition_t *active = esp_ota_get_running_partition();
    const esp_partition_t *next = esp_ota_get_next_update_partition(NULL);
    if (chip.model != CHIP_ESP32P4 || chip.revision < CONFIG_ESP32P4_REV_MIN_FULL ||
        chip.revision > CONFIG_ESP32P4_REV_MAX_FULL) return "Incompatible chip";
    if (!active || !next || active->address == next->address ||
        active->size != 5*1024*1024 || next->size != active->size ||
        !((active->subtype == ESP_PARTITION_SUBTYPE_APP_OTA_0 && next->subtype == ESP_PARTITION_SUBTYPE_APP_OTA_1) ||
          (active->subtype == ESP_PARTITION_SUBTYPE_APP_OTA_1 && next->subtype == ESP_PARTITION_SUBTYPE_APP_OTA_0)))
        return "Incompatible OTA layout";

    ota_offer_t offer;
    const char *error = fetch_offer(&offer);
    if (error) return error;
    uint8_t *data = heap_caps_malloc(offer.size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!data) return "Insufficient PSRAM for update";
    error = install(next, &offer, data);
    heap_caps_free(data);
    if (error) return error;
    ESP_LOGI(TAG, "Verified. Restarting to test the new slot");
    esp_restart();
}

void update_boot_result(bool healthy)
{
    const esp_partition_t *active = esp_ota_get_running_partition();
    esp_ota_img_states_t state;
    if (!active || esp_ota_get_state_partition(active, &state) != ESP_OK ||
        state != ESP_OTA_IMG_PENDING_VERIFY) return;
    esp_err_t err = healthy ? esp_ota_mark_app_valid_cancel_rollback()
                            : esp_ota_mark_app_invalid_rollback_and_reboot();
    if (err != ESP_OK) ESP_LOGE(TAG, "OTA boot confirmation failed (%s)", esp_err_to_name(err));
}
