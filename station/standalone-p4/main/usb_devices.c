#include "sdkconfig.h"
#include "usb_devices.h"
#include "usb_policy.h"
#include <stdio.h>

#if !defined(CONFIG_WS_USB_BENCH) || !CONFIG_WS_USB_BENCH

// The panel's J16 has Rd and input diodes. Firmware cannot supply downstream VBUS.
esp_err_t ws_usb_start(void) { return ESP_ERR_NOT_SUPPORTED; }
esp_err_t ws_capture(void) { return ESP_ERR_NOT_SUPPORTED; }
esp_err_t ws_usb_set_resolution(unsigned h) { (void)h; return ESP_ERR_NOT_SUPPORTED; }
void ws_capture_cancel(void) {}
void ws_usb_status(char *buf, size_t n)
{
    if (buf && n) snprintf(buf, n, "USB off - J16 host wiring unverified");
}

#else

#include <inttypes.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "hal/usb_dwc_hal.h"
#include "usb/usb_host.h"
#include "usb/hid_host.h"
#include "usb/uvc_host.h"

#if !defined(USB_DWC_HAL_INIT_HAS_CONFIG) || !defined(USB_DWC_HAL_CONFIG_FLAG_FSLS_ONLY)
#error "J16 requires a DWC HAL with FS/LS-only initialization"
#endif
#if !defined(CONFIG_USB_HOST_HUBS_SUPPORTED) || defined(CONFIG_USB_HOST_HUB_MULTI_LEVEL) || !defined(CONFIG_USB_HOST_CLIENT_EVENT_HANDLING_PER_CLIENT)
#error "This profile requires one hub tier and per-client event handling"
#endif

#define TAG "station-usb"
#define MAX_CHILDREN 8
#define MAX_ALT 16
#define MAX_MODES 64
#define M10_VID 0x0922
#define M10_PID 0x8003
#define ARRAY_COUNT(a) (sizeof(a) / sizeof((a)[0]))

typedef struct {
    uint32_t bytes_per_sec;
    uint8_t alt, ep;
} endpoint_t;

typedef struct {
    uint8_t addr, iface, port, endpoints;
    uint16_t vid, pid;
    endpoint_t ep[MAX_ALT];
} camera_t;

// Only the client task touches this table. Keep devices open while monitoring
// so unplug notifications arrive even when the webcam has no open stream.
typedef struct {
    usb_device_handle_t handle;
    usb_transfer_t *control;
    bool gone, verified, m10;
    uint8_t addr, port, hid_iface;
    camera_t camera;
} child_t;

static child_t children[MAX_CHILDREN];
static usb_host_client_handle_t monitor;
static hid_host_device_handle_t hid[128];
static hid_host_device_handle_t serving;
static bool table_fault;

// Only fixed-size snapshots cross tasks. No logging, allocation, I/O or copying
// JPEG bytes while holding this lock.
static portMUX_TYPE lock = portMUX_INITIALIZER_UNLOCKED;
static struct {
    bool online, scale, busy, cancelled, fault;
    unsigned scales, cameras, height, epoch;
    esp_err_t init_error;
    camera_t camera;
    int64_t changed, requested;
    unsigned request_epoch;
} state = { .height = 1080, .init_error = ESP_ERR_INVALID_STATE };
static TaskHandle_t capture_task;

static void host_failed(esp_err_t error)
{
    ESP_LOGE(TAG, "USB event processing stopped: %s", esp_err_to_name(error));
    portENTER_CRITICAL(&lock);
    state.online = false;
    state.init_error = error;
    ++state.epoch;
    portEXIT_CRITICAL(&lock);
    app_scale_disconnect();
}

static void publish_devices(void)
{
    unsigned ns = 0, nc = 0;
    camera_t camera = {0};
    hid_host_device_handle_t candidate = NULL;
    for (size_t i = 0; i < ARRAY_COUNT(children); ++i) {
        const child_t *d = &children[i];
        if (!d->handle || d->gone) continue;
        if (d->m10) {
            ++ns;
            if (d->verified) candidate = hid[d->addr];
        }
        if (d->camera.addr) {
            ++nc;
            camera = d->camera;
        }
    }
    if (ns != 1 || table_fault) candidate = NULL;
    if (candidate != serving) {
        app_scale_disconnect(); // also require fresh zero on a new binding
        serving = candidate;
    }
    portENTER_CRITICAL(&lock);
    state.scale = serving != NULL;
    state.scales = ns;
    state.cameras = nc;
    state.camera = camera;
    state.fault = table_fault;
    portEXIT_CRITICAL(&lock);
}

static void topology_changed(void)
{
    int64_t now = esp_timer_get_time();
    portENTER_CRITICAL(&lock);
    ++state.epoch;
    state.changed = now;
    portEXIT_CRITICAL(&lock);
}

static void hid_report(hid_host_device_handle_t dev, const hid_host_interface_event_t event, void *ctx)
{
    unsigned addr = (unsigned)(uintptr_t)ctx;
    if (event == HID_HOST_INTERFACE_EVENT_INPUT_REPORT) {
        portENTER_CRITICAL(&lock);
        bool online = state.online;
        portEXIT_CRITICAL(&lock);
        if (!online || dev != serving) return;
        uint8_t data[8];
        size_t size = 0;
        if (hid_host_device_get_raw_input_report_data(dev, data, sizeof(data), &size) == ESP_OK && size == 6)
            app_scale_report(data, size);
        else app_scale_disconnect();
        return;
    }
    if (hid[addr] == dev) {
        hid[addr] = NULL;
        publish_devices();
    }
    if (event == HID_HOST_INTERFACE_EVENT_DISCONNECTED) {
        // Driver has released the interface and is waiting for user deletion.
        hid_host_device_close(dev);
    } else {
        ESP_LOGW(TAG, "HID interrupted, reattach scale");
    }
}

static void hid_connected(hid_host_device_handle_t dev, const hid_host_driver_event_t event, void *arg)
{
    (void)arg;
    hid_host_dev_params_t p;
    hid_host_dev_info_t info;
    if (event != HID_HOST_DRIVER_EVENT_CONNECTED || hid_host_device_get_params(dev, &p) != ESP_OK
        || p.addr >= ARRAY_COUNT(hid) || !p.addr || p.sub_class || p.proto || hid[p.addr]
        || hid_host_get_device_info(dev, &info) != ESP_OK || info.VID != M10_VID || info.PID != M10_PID) return;

    hid_host_device_config_t cfg = { .callback = hid_report, .callback_arg = (void *)(uintptr_t)p.addr };
    if (hid_host_device_open(dev, &cfg) != ESP_OK) return;
    if (hid_host_device_start(dev) != ESP_OK) {
        hid_host_device_close(dev);
        return;
    }
    hid[p.addr] = dev;
    publish_devices();
}

static void descriptor_received(usb_transfer_t *x)
{
    child_t *d = x->context;
    d->control = NULL;
    const usb_setup_packet_t *req = (const usb_setup_packet_t *)x->data_buffer;
    if (!d->gone && x->status == USB_TRANSFER_STATUS_COMPLETED &&
        x->actual_num_bytes == USB_SETUP_PACKET_SIZE + req->wLength) {
        d->verified = ws_is_scale_descriptor(x->data_buffer + USB_SETUP_PACKET_SIZE,
                                            x->actual_num_bytes - USB_SETUP_PACKET_SIZE);
        if (!d->verified) ESP_LOGW(TAG, "Not an M10 POS scale report descriptor");
    }
    usb_host_transfer_free(x);
    publish_devices();
}

// Issue the request on the monitor, never synchronously in a HID callback.
// Holding the device until completion prevents a disconnect freeing the buffer.
static void read_hid_layout(child_t *d, uint16_t length)
{
    if (!length || length > 1024) return;
    usb_transfer_t *x;
    const int request_size = USB_SETUP_PACKET_SIZE + ((length + 7u) & ~7u); // LS EP0 MPS = 8
    if (usb_host_transfer_alloc(request_size, 0, &x) != ESP_OK) return;
    usb_setup_packet_t *req = (usb_setup_packet_t *)x->data_buffer;
    *req = (usb_setup_packet_t){
        .bmRequestType = 0x81, .bRequest = USB_B_REQUEST_GET_DESCRIPTOR, .wValue = 0x2200,
        .wIndex = d->hid_iface, .wLength = length
    };
    x->device_handle = d->handle;
    x->bEndpointAddress = 0;
    x->callback = descriptor_received;
    x->context = d;
    x->num_bytes = request_size;
    if (usb_host_transfer_submit_control(monitor, x) == ESP_OK) d->control = x;
    else usb_host_transfer_free(x);
}

static unsigned le16(const uint8_t *p) { return p[0] | ((unsigned)p[1] << 8); }

static void inspect(child_t *d)
{
    const usb_config_desc_t *cfg = NULL;
    const usb_device_desc_t *dev = NULL;
    usb_device_info_t info;
    if (usb_host_device_info(d->handle, &info) != ESP_OK ||
        usb_host_get_device_descriptor(d->handle, &dev) != ESP_OK ||
        usb_host_get_active_config_descriptor(d->handle, &cfg) != ESP_OK || !cfg || !dev) return;

    ESP_LOGI(TAG, "port=%u addr=%u %04x:%04x speed=%s cfg=%u len=%u",
             info.parent.port_num, d->addr, dev->idVendor, dev->idProduct,
             info.speed == USB_SPEED_LOW ? "LS" : info.speed == USB_SPEED_FULL ? "FS" : "HS",
             cfg->bConfigurationValue, cfg->wTotalLength);

    // The host consumes hub notifications. A non-root child plus the single-
    // tier Kconfig and fsls_only select the intended topology.
    if (!info.parent.dev_hdl || !info.parent.port_num || info.speed == USB_SPEED_HIGH ||
        cfg->wTotalLength > CONFIG_USB_HOST_CONTROL_TRANSFER_MAX_SIZE || cfg->wTotalLength < sizeof(*cfg)) {
        ESP_LOGW(TAG, "Unsupported USB path, use the qualified powered FS hub");
        return;
    }

    d->port = info.parent.port_num;
    camera_t cam = { .addr = d->addr, .port = d->port, .vid = dev->idVendor, .pid = dev->idProduct };
    unsigned hid_count = 0, vc_count = 0, vs_count = 0, report_len = 0;
    bool in_hid = false, in_video = false, irq = false;
    uint8_t alt = 0;
    const uint8_t *raw = (const uint8_t *)cfg;
    for (size_t i = 0; i < cfg->wTotalLength;) {
        const uint8_t *p = raw + i;
        if (cfg->wTotalLength - i < 2 || p[0] < 2 || p[0] > cfg->wTotalLength - i) return;
        if (p[1] == 4) { // interface descriptor
            if (p[0] < 9) return;
            alt = p[3];
            in_hid = !alt && p[5] == 3 && p[6] == 0 && p[7] == 0;
            in_video = p[5] == 14 && p[6] == 2;
            if (in_hid) { ++hid_count; d->hid_iface = p[2]; }
            if (!alt && p[5] == 14 && p[6] == 1) ++vc_count;
            if (!alt && in_video) { ++vs_count; cam.iface = p[2]; }
        } else if (in_hid && p[1] == 0x21 && p[0] >= 9 && p[5] && p[6] == 0x22) {
            report_len = le16(p+7);
        } else if (p[1] == 5 && p[0] >= 7 && (p[2] & 0x80)) {
            const unsigned mps = le16(p+4);
            if (in_hid && (p[3] & 3) == 3 && mps >= 6 && mps <= 8) irq = true;
            if (in_video && mps && cam.endpoints < MAX_ALT) {
                endpoint_t ep = { .alt = alt, .ep = p[2] };
                if ((p[3] & 3) == 1 && mps <= 1023 && p[6] && p[6] <= 16)
                    ep.bytes_per_sec = mps * 1000u / (1u << (p[6] - 1));
                if ((p[3] & 3) == 2 && mps <= 64) ep.bytes_per_sec = 1500000u;
                if (ep.bytes_per_sec) cam.ep[cam.endpoints++] = ep;
            }
        }
        i += p[0];
    }
    if (info.speed == USB_SPEED_LOW && dev->idVendor == M10_VID && dev->idProduct == M10_PID &&
        hid_count == 1 && irq) {
        d->m10 = true;
        read_hid_layout(d, report_len);
    } else if (info.speed == USB_SPEED_FULL && vc_count == 1 && vs_count == 1 && cam.endpoints) {
        d->camera = cam;
    }
}

static void device_event(const usb_host_client_event_msg_t *event, void *arg)
{
    (void)arg;
    if (event->event == USB_HOST_CLIENT_EVENT_NEW_DEV) {
        topology_changed();
        const unsigned addr = event->new_dev.address;
        if (!addr || addr >= ARRAY_COUNT(hid)) return;
        child_t *d = NULL;
        for (size_t i = 0; i < ARRAY_COUNT(children); ++i) {
            if (!children[i].handle) { d = &children[i]; break; }
        }
        if (!d) {
            table_fault = true;
            ESP_LOGE(TAG, "Too many peripherals, reduce device count and restart");
        } else if (usb_host_device_open(monitor, addr, &d->handle) == ESP_OK) {
            d->addr = addr;
            inspect(d);
        }
    } else if (event->event == USB_HOST_CLIENT_EVENT_DEV_GONE) {
        topology_changed();
        for (size_t i = 0; i < ARRAY_COUNT(children); ++i)
            if (children[i].handle == event->dev_gone.dev_hdl) children[i].gone = true;
    }
    publish_devices();
}

static void client_loop(void *arg)
{
    (void)arg;
    for (;;) {
        // Serialize HID and topology callbacks without blocking the USB daemon.
        esp_err_t result = usb_host_client_handle_events(monitor, 1);
        if (result == ESP_OK || result == ESP_ERR_TIMEOUT) result = hid_host_handle_events(0);
        if (result != ESP_OK && result != ESP_ERR_TIMEOUT) {
            host_failed(result);
            vTaskDelete(NULL);
        }
        // The pinned UVC driver closes its temporary handle before parsing
        // the frame list. Hold our reference while the camera worker runs.
        portENTER_CRITICAL(&lock);
        bool capturing = state.busy;
        portEXIT_CRITICAL(&lock);
        for (size_t i = 0; i < ARRAY_COUNT(children); ++i) {
            child_t *d = &children[i];
            if (capturing && d->camera.addr) continue;
            if (d->gone && !d->control && usb_host_device_close(monitor, d->handle) == ESP_OK)
                *d = (child_t){0};
        }
    }
}

// The UVC driver owns all stream buffers. Copy one selected frame into a
// bounded slot, return the original immediately and validate off the USB task.
static struct {
    uint8_t *slot;
    size_t length;
    unsigned width, height, seen;
    int64_t started;
    bool active, copying, bad, removed, stuck;
} photo;

static void stream_event(const uvc_host_stream_event_data_t *e, void *arg)
{
    (void)arg;
    portENTER_CRITICAL(&lock);
    if (e->type == UVC_HOST_DEVICE_DISCONNECTED) photo.removed = true;
    photo.bad = true;
    portEXIT_CRITICAL(&lock);
}

static bool frame_received(const uvc_host_frame_t *frame, void *arg)
{
    (void)arg;
    int64_t now = esp_timer_get_time();
    portENTER_CRITICAL(&lock);
    bool take = photo.active && !photo.bad && !photo.copying && !photo.length &&
                !state.cancelled && state.epoch == state.request_epoch &&
                ++photo.seen > 1 && now - photo.started >= WS_SETTLE_MS * 1000 &&
                now - state.requested < WS_CAPTURE_MS * 1000;
    if (take && (!frame || !frame->data || frame->data_len == 0 ||
                 frame->data_len > frame->data_buffer_len || frame->data_len > WS_JPEG_MAX ||
                 frame->vs_format.format != UVC_VS_FORMAT_MJPEG ||
                 frame->vs_format.h_res != photo.width || frame->vs_format.v_res != photo.height)) {
        photo.bad = true;
        take = false;
    }
    if (take) photo.copying = true;
    portEXIT_CRITICAL(&lock);
    if (take) {
        memcpy(photo.slot, frame->data, frame->data_len);
        portENTER_CRITICAL(&lock);
        photo.length = frame->data_len;
        photo.copying = false;
        portEXIT_CRITICAL(&lock);
    }
    return true;
}

static uint32_t choose_interval(uint8_t addr, unsigned width, unsigned height)
{
    size_t count = 0;
    if (uvc_host_get_frame_list(addr, 0, NULL, &count) != ESP_OK || !count || count > MAX_MODES)
        return 0;
    size_t capacity = count;
    uvc_host_frame_info_t *list = calloc(count, sizeof(*list));
    if (!list) return 0;
    uint32_t best = 0;
    if (uvc_host_get_frame_list(addr, 0, (uvc_host_frame_info_t (*)[])list, &count) == ESP_OK && count <= capacity) {
        for (size_t i = 0; i < count; ++i) {
            const uvc_host_frame_info_t *m = &list[i];
            if (m->format != UVC_VS_FORMAT_MJPEG) continue;
            uint32_t interval = 0;
            if (m->interval_type != 0 && m->interval_type <= CONFIG_UVC_INTERVAL_ARRAY_SIZE) {
                interval = ws_discrete_interval(m->interval, m->interval_type);
            } else if (m->interval_type == 0 && m->interval_step &&
                       m->interval_max <= UINT32_MAX - m->interval_step &&
                       m->interval_max >= m->interval_min &&
                       (m->interval_max - m->interval_min) / m->interval_step <= 65535u) {
                interval = ws_range_interval(m->interval_min, m->interval_max, m->interval_step);
            }
            ESP_LOGI(TAG, "FS MJPEG %ux%u longest eligible interval=%" PRIu32 " x100ns",
                     m->h_res, m->v_res, interval);
            if (m->h_res == width && m->v_res == height && interval > best) best = interval;
        }
    }
    free(list);
    return best;
}

static bool expired(void)
{
    int64_t now = esp_timer_get_time();
    portENTER_CRITICAL(&lock);
    bool done = state.cancelled || state.epoch != state.request_epoch || photo.bad ||
                (now - state.requested >= WS_CAPTURE_MS * 1000);
    portEXIT_CRITICAL(&lock);
    return done;
}

static uint32_t selected_rate(const camera_t *cam, uvc_host_stream_hdl_t stream)
{
    uint8_t alt = 0;
    if (cam->endpoints != 1 || cam->ep[0].alt != 0) {
        if (uvc_host_stream_send_custom_request(stream, 0x81, USB_B_REQUEST_GET_INTERFACE,
                                                0, cam->iface, 1, &alt) != ESP_OK) return 0;
    }
    for (unsigned i = 0; i < cam->endpoints; ++i) {
        const endpoint_t *e = &cam->ep[i];
        if (e->alt == alt) {
            ESP_LOGI(TAG, "port=%u VS=%u alt=%u EP=%02x ceiling=%" PRIu32 " B/s",
                     cam->port, cam->iface, alt, e->ep, e->bytes_per_sec);
            return e->bytes_per_sec;
        }
    }
    return 0;
}

static const char *capture_once(const camera_t *cam, unsigned height)
{
    const unsigned width = ws_mode_width(height);
    const uint32_t interval = choose_interval(cam->addr, width, height);
    if (!interval) return "No matching FS MJPEG mode";
    if (expired()) return "USB changed during capture";
    if (!photo.slot) photo.slot = heap_caps_malloc(WS_JPEG_MAX, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!photo.slot) return "No camera memory";
    const uvc_host_stream_config_t config = {
        .event_cb = stream_event, .frame_cb = frame_received,
        .usb = {.dev_addr = cam->addr, .vid = cam->vid, .pid = cam->pid, .uvc_stream_index = 0},
        .vs_format = {.h_res = width, .v_res = height, .fps = 10000000.0f / interval,
                      .format = UVC_VS_FORMAT_MJPEG},
        .advanced = {
            .number_of_frame_buffers = 2, .frame_size = WS_JPEG_MAX,
            .frame_heap_caps = MALLOC_CAP_8BIT | MALLOC_CAP_SPIRAM, .number_of_urbs = 4,
        },
    };
    uvc_host_stream_hdl_t stream = NULL;
    esp_err_t result = uvc_host_stream_open(&config, pdMS_TO_TICKS(600), &stream);
    if (result != ESP_OK) return "Camera open failed";
    const char *error = "MJPEG negotiation failed";
    bool running = false;
    uint32_t rate = 0;
    uvc_host_stream_format_t actual;
    if (uvc_host_stream_format_get(stream, &actual) == ESP_OK && actual.h_res == width &&
        actual.v_res == height && actual.format == UVC_VS_FORMAT_MJPEG &&
        fabsf(actual.fps - config.vs_format.fps) < 0.001f && !expired() &&
        uvc_host_stream_start(stream) == ESP_OK) {
        running = true;
        rate = selected_rate(cam, stream);
        if (!rate) {
            error = "Cannot verify camera endpoint";
        } else {
            const int64_t started = esp_timer_get_time();
            portENTER_CRITICAL(&lock);
            photo.width = width;
            photo.height = height;
            photo.started = started;
            photo.active = true;
            portEXIT_CRITICAL(&lock);
            error = "Camera timeout or USB interruption";
            while (!expired()) {
                portENTER_CRITICAL(&lock);
                bool ready = photo.length > 0;
                portEXIT_CRITICAL(&lock);
                if (ready) { error = NULL; break; }
                vTaskDelay(pdMS_TO_TICKS(10));
            }
        }
    }
    portENTER_CRITICAL(&lock);
    photo.active = false;
    bool gone = photo.removed;
    portEXIT_CRITICAL(&lock);
    if (running && !gone && uvc_host_stream_stop(stream) != ESP_OK) error = "Camera stop failed";
    result = uvc_host_stream_close(stream);
    if (result == ESP_ERR_INVALID_STATE) {
        vTaskDelay(pdMS_TO_TICKS(100));
        result = uvc_host_stream_close(stream);
    }
    if (result != ESP_OK) {
        portENTER_CRITICAL(&lock);
        photo.stuck = true;
        portEXIT_CRITICAL(&lock);
        return "Camera busy - restart station";
    }
    if (error) return error;
    if (expired()) return "Capture expired";
    if (!ws_payload_fits(photo.length, interval, rate)) return "Image exceeds endpoint budget";
    if (!ws_jpeg_matches(photo.slot, photo.length, width, height)) return "Invalid JPEG - retake";
    if (expired()) return "Capture expired";
    ESP_LOGI(TAG, "Captured %ux%u, %u bytes", width, height, (unsigned)photo.length);
    return NULL;
}

static void camera_loop(void *arg)
{
    (void)arg;
    for (;;) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        portENTER_CRITICAL(&lock);
        camera_t cam = state.camera;
        unsigned height = state.height;
        photo.length = 0;
        photo.seen = 0;
        photo.bad = photo.removed = false;
        portEXIT_CRITICAL(&lock);
        const char *error = expired() ? "Camera disconnected" : capture_once(&cam, height);
        portENTER_CRITICAL(&lock);
        bool cancelled = state.cancelled;
        if (state.request_epoch != state.epoch) error = "USB changed - retry";
        portEXIT_CRITICAL(&lock);
        if (!cancelled) {
            if (error) app_photo_error(error);
            else app_photo(photo.slot, photo.length, ws_mode_width(height), height);
        }
        // Do not recycle memory if a close failed with driver callbacks still in flight.
        if (!photo.stuck && photo.slot) {
            memset(photo.slot, 0, photo.length);
            heap_caps_free(photo.slot);
            photo.slot = NULL;
        }
        portENTER_CRITICAL(&lock);
        state.busy = false;
        portEXIT_CRITICAL(&lock);
    }
}

static esp_err_t start_host(void)
{
    const usb_host_config_t host = {
        .intr_flags = ESP_INTR_FLAG_LEVEL1, .fsls_only = true,
        .peripheral_map = 0, .root_port_unpowered = true,
    };
    esp_err_t result = usb_host_install(&host);
    if (result != ESP_OK) return result;
    const usb_host_client_config_t client = {
        .max_num_event_msg = 32, .async.client_event_callback = device_event,
    };
    const hid_host_driver_config_t hid_config = { .callback = hid_connected };
    const uvc_host_driver_config_t video_config = {
        .create_background_task = true, .driver_task_stack_size = 6144,
        .driver_task_priority = 9, .xCoreID = tskNO_AFFINITY,
    };
    // Start the host exactly once. A partial startup never powers the port,
    // leaves the failing profile offline, and requires reboot for a fresh init.
    if ((result = usb_host_client_register(&client, &monitor)) != ESP_OK ||
        (result = hid_host_install(&hid_config)) != ESP_OK ||
        (result = uvc_host_install(&video_config)) != ESP_OK) return result;
    if (xTaskCreate(client_loop, "usb-pos", 6144, NULL, 10, NULL) != pdPASS ||
        xTaskCreate(camera_loop, "usb-photo", 6144, NULL, 7, &capture_task) != pdPASS)
        return ESP_ERR_NO_MEM;
    return usb_host_lib_set_root_port_power(true);
}

static void daemon_loop(void *arg)
{
    esp_err_t result = start_host();
    portENTER_CRITICAL(&lock);
    state.online = result == ESP_OK;
    state.init_error = result;
    portEXIT_CRITICAL(&lock);
    xSemaphoreGive((SemaphoreHandle_t)arg);
    if (result != ESP_OK) vTaskDelete(NULL);
    for (;;) {
        uint32_t flags = 0;
        result = usb_host_lib_handle_events(portMAX_DELAY, &flags);
        if (result != ESP_OK && result != ESP_ERR_TIMEOUT) {
            host_failed(result);
            vTaskDelete(NULL);
        }
    }
}

esp_err_t ws_usb_start(void)
{
    static bool attempted;
    if (attempted) return ESP_ERR_INVALID_STATE;
    attempted = true;
    SemaphoreHandle_t ready = xSemaphoreCreateBinary();
    if (!ready || xTaskCreate(daemon_loop, "usb-lib", 6144, ready, 14, NULL) != pdPASS) {
        if (ready) vSemaphoreDelete(ready);
        host_failed(ESP_ERR_NO_MEM);
        return ESP_ERR_NO_MEM;
    }
    xSemaphoreTake(ready, portMAX_DELAY);
    vSemaphoreDelete(ready);
    portENTER_CRITICAL(&lock);
    esp_err_t result = state.init_error;
    portEXIT_CRITICAL(&lock);
    return result;
}

esp_err_t ws_usb_set_resolution(unsigned height)
{
    if (!ws_mode_width(height)) return ESP_ERR_INVALID_ARG;
    portENTER_CRITICAL(&lock);
    bool busy = state.busy;
    if (!busy) state.height = height;
    portEXIT_CRITICAL(&lock);
    return busy ? ESP_ERR_INVALID_STATE : ESP_OK;
}

esp_err_t ws_capture(void)
{
    int64_t now = esp_timer_get_time();
    esp_err_t result = ESP_OK;
    portENTER_CRITICAL(&lock);
    if (!state.online || state.busy || state.fault || photo.stuck || state.cameras > 1 ||
        now - state.changed < 250000) result = ESP_ERR_INVALID_STATE;
    else if (state.cameras == 0) result = ESP_ERR_NOT_FOUND;
    else {
        state.busy = true;
        state.request_epoch = state.epoch;
        state.cancelled = false;
        state.requested = now;
    }
    portEXIT_CRITICAL(&lock);
    if (result == ESP_OK) xTaskNotifyGive(capture_task);
    return result;
}

void ws_capture_cancel(void)
{
    portENTER_CRITICAL(&lock);
    if (state.busy) state.cancelled = true;
    portEXIT_CRITICAL(&lock);
}

void ws_usb_status(char *buf, size_t n)
{
    if (!buf || !n) return;
    portENTER_CRITICAL(&lock);
    const bool scale = state.scale, busy = state.busy, fault = state.fault, stuck = photo.stuck;
    const unsigned ns = state.scales, nc = state.cameras, height = state.height;
    const esp_err_t init = state.init_error;
    portEXIT_CRITICAL(&lock);
    if (init != ESP_OK) snprintf(buf, n, "USB offline: %s", esp_err_to_name(init));
    else if (fault) snprintf(buf, n, "Too many USB devices");
    else snprintf(buf, n, "M10 %s | UVC %s (%up requested)",
        ns > 1 ? "ambiguous" : scale ? "LS" : ns ? "unverified" : "absent",
        nc > 1 ? "ambiguous" : stuck ? "restart" : !nc ? "absent" : busy ? "capturing" : "FS", height);
}
#endif
