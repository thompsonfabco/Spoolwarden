// Elecrow DHE04005D, CrowPanel Advance ESP32-P4 5.0 V1.0 only.
// RGB and STC8 reference: Elecrow 7fb059ac, IDF lessons 06, 07 and 11.
#include "board.h"

#include <stdatomic.h>
#include <string.h>

#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "esp_attr.h"
#include "esp_check.h"
#include "esp_lcd_panel_ops.h"
#include "esp_lcd_panel_rgb.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lvgl.h"

#define WIDTH 800
#define HEIGHT 480
#define TOUCH_RST GPIO_NUM_36
#define TOUCH_INT GPIO_NUM_42

static const char *const TAG = "crowpanel";
static i2c_master_bus_handle_t bus;
static i2c_master_dev_handle_t stc8, touch;
static esp_lcd_panel_handle_t lcd;
static SemaphoreHandle_t frame_done;
static atomic_bool touch_ok;

// The IDF master serializes individual transactions on controller 0. Share it
// with the PN532 on J13 (marked I2C1). Never reset the bus for a missing tag.
static esp_err_t add_device(uint8_t address, uint32_t hz, i2c_master_dev_handle_t *handle)
{
    const i2c_device_config_t config = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = address,
        .scl_speed_hz = hz,
    };
    return i2c_master_bus_add_device(bus, &config, handle);
}

static esp_err_t set_stc8(uint8_t reg, uint8_t value)
{
    const uint8_t data[] = {reg, value};
    if (!stc8) return ESP_ERR_INVALID_STATE;
    return i2c_master_transmit(stc8, data, sizeof(data), 25);
}

void board_backlight(unsigned percent)
{
    // STC8 PWM channel 0 at register 0x20. Keep CSI reset untouched.
    if (set_stc8(0x20, percent > 100 ? 100 : percent) != ESP_OK) {
        ESP_LOGW(TAG, "Backlight command failed");
    }
}

esp_err_t board_amplifier(bool enabled)
{
    // STC8 output 2 drives AUDIO_OUT_SD_P10, low enables audio.
    return set_stc8(0x18 + 2, !enabled);
}

bool board_touch_online(void)
{
    return atomic_load(&touch_ok);
}

static uint32_t tick_ms(void)
{
    return (uint32_t)(esp_timer_get_time() / 1000);
}

static esp_err_t read_touch(uint16_t reg, uint8_t *data, size_t size)
{
    const uint8_t command[] = {(uint8_t)(reg >> 8), (uint8_t)reg};
    return i2c_master_transmit_receive(touch, command, 2, data, size, 20);
}

static esp_err_t select_touch_address(bool alternate)
{
    // GPIO36 shares DOWNLOAD_BOOT. This sequence runs only after boot. Use
    // open drain for reset so the BOOT switch cannot short an output high.
    const gpio_config_t rst = {
        .pin_bit_mask = 1ULL << TOUCH_RST,
        .mode = GPIO_MODE_OUTPUT_OD,
        .pull_up_en = GPIO_PULLUP_ENABLE,
    };
    const gpio_config_t irq = {
        .pin_bit_mask = 1ULL << TOUCH_INT,
        .mode = GPIO_MODE_OUTPUT,
    };
    ESP_RETURN_ON_ERROR(gpio_config(&rst), TAG, "touch RST");
    ESP_RETURN_ON_ERROR(gpio_set_level(TOUCH_RST, 0), TAG, "touch reset");
    ESP_RETURN_ON_ERROR(gpio_config(&irq), TAG, "touch INT");
    ESP_RETURN_ON_ERROR(gpio_set_level(TOUCH_INT, 0), TAG, "touch INT low");
    vTaskDelay(pdMS_TO_TICKS(12) + 1);
    ESP_RETURN_ON_ERROR(gpio_set_level(TOUCH_INT, alternate), TAG, "GT911 address");
    vTaskDelay(pdMS_TO_TICKS(2) + 1);
    ESP_RETURN_ON_ERROR(gpio_set_level(TOUCH_RST, 1), TAG, "release GT911 reset");
    vTaskDelay(pdMS_TO_TICKS(10) + 1);
    ESP_RETURN_ON_ERROR(gpio_set_level(TOUCH_INT, 0), TAG, "GT911 sync");
    vTaskDelay(pdMS_TO_TICKS(50) + 1);
    ESP_RETURN_ON_ERROR(gpio_set_direction(TOUCH_INT, GPIO_MODE_INPUT), TAG, "release INT");

    const uint8_t address = alternate ? 0x14 : 0x5d;
    if (i2c_master_probe(bus, address, 20) != ESP_OK) return ESP_ERR_NOT_FOUND;
    ESP_RETURN_ON_ERROR(add_device(address, 400000, &touch), TAG, "GT911 handle");
    uint8_t product[4] = {0};
    if (read_touch(0x8140, product, sizeof(product)) == ESP_OK &&
        memcmp(product, "911", 3) == 0) {
        return ESP_OK;
    }
    i2c_master_bus_rm_device(touch);
    touch = NULL;
    return ESP_ERR_NOT_FOUND;
}

static void touch_read(lv_indev_t *input, lv_indev_data_t *data)
{
    static lv_point_t point;
    static bool pressed, suppress;
    static uint32_t last_report;
    static uint32_t retry_at;
    const uint32_t now = tick_ms();
    uint8_t bytes[9]; // status, track ID, X, Y, area, reserved
    const uint8_t clear[] = {0x81, 0x4e, 0};
    data->point = point;
    data->state = LV_INDEV_STATE_RELEASED;
    if (!board_touch_online() && (int32_t)(now - retry_at) < 0) return;

    if (read_touch(0x814e, bytes, sizeof(bytes)) != ESP_OK) goto io_failure;
    atomic_store(&touch_ok, true);
    if (bytes[0] & 0x80) {
        if (i2c_master_transmit(touch, clear, sizeof(clear), 20) != ESP_OK) goto io_failure;
        const unsigned count = bytes[0] & 0xf;
        const unsigned x = bytes[2] | (bytes[3] << 8);
        const unsigned y = bytes[4] | (bytes[5] << 8);
        if (count == 0) {
            suppress = false;
            pressed = false;
        } else {
            if (count != 1 || x >= WIDTH || y >= HEIGHT || (bytes[0] & 0x10)) goto cancel;
            if (suppress) return;
            point.x = x;
            point.y = y;
            pressed = true;
        }
        last_report = now;
    } else if (pressed && now - last_report > 250) {
        goto cancel;
    }
    data->point = point;
    data->state = pressed ? LV_INDEV_STATE_PRESSED : LV_INDEV_STATE_RELEASED;
    return;

io_failure:
    atomic_store(&touch_ok, false);
    retry_at = now + 500;
cancel:
    // A broken bus or multi-touch must not turn into a click on a Save button.
    if (pressed) lv_indev_reset(input, NULL);
    pressed = false;
    suppress = true;
}

static bool IRAM_ATTR frame_complete(esp_lcd_panel_handle_t panel,
                                    const esp_lcd_rgb_panel_event_data_t *event, void *arg)
{
    (void)panel;
    (void)event;
    BaseType_t wake = pdFALSE;
    xSemaphoreGiveFromISR((SemaphoreHandle_t)arg, &wake);
    return wake == pdTRUE;
}

static void display_flush(lv_display_t *display, const lv_area_t *area, uint8_t *pixels)
{
    (void)area;
    // LVGL direct mode supplies a full framebuffer even for a dirty rectangle.
    // Submit once after the last area and wait for the RGB DMA link switch.
    if (lv_display_flush_is_last(display)) {
        xSemaphoreTake(frame_done, 0);
        esp_err_t err = esp_lcd_panel_draw_bitmap(lcd, 0, 0, WIDTH, HEIGHT, pixels);
        if (err != ESP_OK || xSemaphoreTake(frame_done, pdMS_TO_TICKS(120)) != pdTRUE) {
            ESP_LOGE(TAG, "RGB frame switch failed");
        }
    }
    lv_display_flush_ready(display);
}

static esp_err_t display_init(void)
{
    const esp_lcd_rgb_panel_config_t config = {
        .clk_src = LCD_CLK_SRC_DEFAULT,
        .timings = {
            .pclk_hz = 18000000,
            .h_res = WIDTH, .v_res = HEIGHT,
            .hsync_pulse_width = 4, .hsync_back_porch = 8, .hsync_front_porch = 8,
            .vsync_pulse_width = 4, .vsync_back_porch = 16, .vsync_front_porch = 16,
            .flags = {.pclk_active_neg = true, .pclk_idle_high = true},
        },
        .data_width = 16,
        .in_color_format = LCD_COLOR_FMT_RGB565,
        .num_fbs = 2, .dma_burst_size = 64,
        .hsync_gpio_num = 40, .vsync_gpio_num = 41, .de_gpio_num = 2,
        .pclk_gpio_num = 3, .disp_gpio_num = -1,
        .data_gpio_nums = {8, 7, 6, 5, 4, 14, 13, 12, 11, 10, 9, 19, 18, 17, 16, 15},
        .flags.fb_in_psram = true,
    };
    frame_done = xSemaphoreCreateBinary();
    if (!frame_done) return ESP_ERR_NO_MEM;
    ESP_RETURN_ON_ERROR(esp_lcd_new_rgb_panel(&config, &lcd), TAG, "RGB panel");
    const esp_lcd_rgb_panel_event_callbacks_t callbacks = {.on_frame_buf_complete = frame_complete};
    ESP_RETURN_ON_ERROR(esp_lcd_rgb_panel_register_event_callbacks(lcd, &callbacks, frame_done),
                        TAG, "frame completion");
    ESP_RETURN_ON_ERROR(esp_lcd_panel_reset(lcd), TAG, "LCD reset");
    ESP_RETURN_ON_ERROR(esp_lcd_panel_init(lcd), TAG, "LCD start");
    void *front, *back;
    ESP_RETURN_ON_ERROR(esp_lcd_rgb_panel_get_frame_buffer(lcd, 2, &front, &back),
                        TAG, "PSRAM framebuffers");

    lv_init();
    lv_tick_set_cb(tick_ms);
    lv_display_t *display = lv_display_create(WIDTH, HEIGHT);
    if (!display) return ESP_ERR_NO_MEM;
    lv_display_set_color_format(display, LV_COLOR_FORMAT_RGB565);
    lv_display_set_buffers(display, back, front, WIDTH * HEIGHT * 2, LV_DISPLAY_RENDER_MODE_DIRECT);
    lv_display_set_flush_cb(display, display_flush);
    return ESP_OK;
}

esp_err_t board_init(void)
{
    const i2c_master_bus_config_t config = {
        .i2c_port = 0, .sda_io_num = 45, .scl_io_num = 46,
        .clk_source = I2C_CLK_SRC_DEFAULT, .glitch_ignore_cnt = 7,
    };
    ESP_RETURN_ON_ERROR(i2c_new_master_bus(&config, &bus), TAG, "shared I2C");
    ESP_RETURN_ON_ERROR(add_device(0x2f, 100000, &stc8), TAG, "STC8");
    vTaskDelay(pdMS_TO_TICKS(200));
    ESP_RETURN_ON_ERROR(set_stc8(0x20, 0), TAG, "STC8 PWM");
    board_amplifier(false);
    ESP_RETURN_ON_ERROR(display_init(), TAG, "LCD");
    if (select_touch_address(false) == ESP_OK || select_touch_address(true) == ESP_OK) {
        lv_indev_t *input = lv_indev_create();
        if (!input) return ESP_ERR_NO_MEM;
        lv_indev_set_type(input, LV_INDEV_TYPE_POINTER);
        lv_indev_set_read_cb(input, touch_read);
        atomic_store(&touch_ok, true);
    } else {
        ESP_LOGW(TAG, "GT911 unavailable, check J13 with power removed");
    }
    board_backlight(80);
    return ESP_OK;
}
