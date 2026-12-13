// CrowPanel V1.0. The two NS4168 outputs use I2S1 and the on-board PDM
// microphone uses the left slot of I2S0 (Elecrow IDF Lesson11).
#include "audio.h"
#include "board.h"
#include "net_policy.h"

#include <stdbool.h>
#include <string.h>

#include "driver/i2s_pdm.h"
#include "driver/i2s_std.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

enum {
    BLOCK = AUDIO_RATE_HZ / 100, // 10 ms
    DMA_BLOCKS = 4,
    TAIL_US = (DMA_BLOCKS + 2) * 10000,
    FADE = AUDIO_RATE_HZ / 500,
};

static const char *const TAG = "audio";
static i2s_chan_handle_t tx, rx;
static SemaphoreHandle_t lock;
static TaskHandle_t worker;
static int16_t *fifo, *recording;
static size_t head, queued, captured;
static bool rx_active, amp_enabled, tail_pending;
static int64_t drain_until_us, deadline_us;
static int16_t last_sample;

static esp_err_t speaker_init(void)
{
    i2s_chan_config_t channel = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
    channel.auto_clear_after_cb = true;
    channel.dma_desc_num = DMA_BLOCKS;
    channel.dma_frame_num = BLOCK;
    esp_err_t err = i2s_new_channel(&channel, &tx, NULL);
    if (err != ESP_OK) return err;
    const i2s_std_config_t format = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_RATE_HZ),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED, .bclk = 22, .ws = 21,
            .dout = 23, .din = I2S_GPIO_UNUSED,
        },
    };
    err = i2s_channel_init_std_mode(tx, &format);
    return err == ESP_OK ? i2s_channel_enable(tx) : err;
}

static esp_err_t microphone_init(void)
{
    i2s_chan_config_t channel = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    channel.dma_desc_num = DMA_BLOCKS;
    channel.dma_frame_num = BLOCK;
    esp_err_t err = i2s_new_channel(&channel, NULL, &rx);
    if (err != ESP_OK) return err;
    const i2s_pdm_rx_config_t format = {
        .clk_cfg = I2S_PDM_RX_CLK_DEFAULT_CONFIG(AUDIO_RATE_HZ),
        .slot_cfg = I2S_PDM_RX_SLOT_PCM_FMT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO),
        .gpio_cfg = {.clk = 24, .din = 25},
    };
    // No microphone clock until the operator presses the button.
    return i2s_channel_init_pdm_rx_mode(rx, &format);
}

static esp_err_t mute_output(void)
{
    if (!amp_enabled) return ESP_OK;
    esp_err_t err = board_amplifier(false);
    if (err == ESP_OK) amp_enabled = false;
    return err;
}

static void clear_output(void)
{
    head = queued = 0;
    last_sample = 0;
    tail_pending = false;
    memset(fifo, 0, AUDIO_RATE_HZ * sizeof(*fifo));
    // Leave TX clocked with zero fill. Do not unmute for the next prompt
    // until all outstanding DMA blocks containing the old one have drained.
    if (amp_enabled) {
        mute_output();
        drain_until_us = esp_timer_get_time() + TAIL_US;
    }
}

static esp_err_t stop_mic(void)
{
    if (!rx_active) return ESP_OK;
    esp_err_t err = i2s_channel_disable(rx);
    if (err == ESP_OK) rx_active = false;
    return err;
}

static void erase_recording(void)
{
    if (recording) {
        net_erase(recording, AUDIO_PTT_MAX_SAMPLES * sizeof(*recording));
        heap_caps_free(recording);
        recording = NULL;
    }
    captured = 0;
}

static void record_block(void)
{
    if (esp_timer_get_time() >= deadline_us || captured >= AUDIO_PTT_MAX_SAMPLES) {
        stop_mic();
        return;
    }
    size_t left = AUDIO_PTT_MAX_SAMPLES - captured;
    size_t bytes = (left < BLOCK ? left : BLOCK) * sizeof(int16_t);
    size_t read = 0;
    esp_err_t err = i2s_channel_read(rx, recording + captured, bytes, &read, 30);
    if (err != ESP_OK || read != bytes) {
        ESP_LOGW(TAG, "Incomplete PDM block, recording discarded");
        stop_mic();
        erase_recording();
        return;
    }
    captured += read / sizeof(int16_t);
}

static void play_block(void)
{
    if (!amp_enabled) {
        if (board_amplifier(true) != ESP_OK) {
            ESP_LOGW(TAG, "Amplifier unavailable");
            clear_output();
            return;
        }
        amp_enabled = true;
    }
    int16_t stereo[BLOCK * 2];
    const size_t available = queued < BLOCK ? queued : BLOCK;
    for (size_t i = 0; i < available; i++) {
        last_sample = fifo[head];
        fifo[head] = 0;
        head = (head + 1) % AUDIO_RATE_HZ;
        stereo[i * 2] = stereo[i * 2 + 1] = last_sample;
    }
    queued -= available;
    // Smooth a short final packet or a network underflow into silence.
    for (size_t i = available; i < BLOCK; i++) {
        int offset = (int)(i - available);
        int sample = offset < FADE ? last_sample * (FADE - offset) / FADE : 0;
        stereo[i * 2] = stereo[i * 2 + 1] = sample;
    }
    tail_pending = available == BLOCK;
    if (!tail_pending) last_sample = 0;
    size_t written = 0;
    if (i2s_channel_write(tx, stereo, sizeof(stereo), &written, 30) != ESP_OK ||
        written != sizeof(stereo)) {
        ESP_LOGW(TAG, "Incomplete output block, playback stopped");
        clear_output();
        return;
    }
    drain_until_us = esp_timer_get_time() + TAIL_US;
}

static void audio_task(void *arg)
{
    (void)arg;
    for (;;) {
        // Bound the mutex hold to one 10 ms I/O block. An idle device
        // consumes no PCM and wakes only for playback or a physical press.
        xSemaphoreTake(lock, portMAX_DELAY);
        const int64_t now = esp_timer_get_time();
        TickType_t wait = pdMS_TO_TICKS(1);
        if (rx_active && !recording) {
            stop_mic();
        } else if (rx_active) {
            record_block();
        } else if (recording) {
            // A release at the recording limit may still collect the result.
            if (now > deadline_us + 3000000) erase_recording();
            wait = pdMS_TO_TICKS(50);
        } else if (queued || tail_pending) {
            if (amp_enabled || now >= drain_until_us) play_block();
        } else if (amp_enabled) {
            if (now >= drain_until_us) mute_output();
            wait = pdMS_TO_TICKS(10);
        } else {
            wait = portMAX_DELAY;
        }
        xSemaphoreGive(lock);
        ulTaskNotifyTake(pdTRUE, wait);
    }
}

esp_err_t audio_init(void)
{
    if (worker) return ESP_ERR_INVALID_STATE;
    esp_err_t err = board_amplifier(false);
    if (err != ESP_OK) return err;
    lock = xSemaphoreCreateMutex();
    fifo = heap_caps_calloc(AUDIO_RATE_HZ, sizeof(*fifo), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!lock || !fifo) {
        err = ESP_ERR_NO_MEM;
        goto fail;
    }
    err = speaker_init();
    if (err != ESP_OK) goto fail;
    if (microphone_init() != ESP_OK) {
        ESP_LOGW(TAG, "PDM unavailable, voice output only");
        if (rx) i2s_del_channel(rx);
        rx = NULL;
    }
    if (xTaskCreate(audio_task, "audio", 4096, NULL, 5, &worker) == pdPASS) return ESP_OK;
    i2s_channel_disable(tx);
    err = ESP_ERR_NO_MEM;
fail:
    if (tx) i2s_del_channel(tx);
    if (rx) i2s_del_channel(rx);
    if (lock) vSemaphoreDelete(lock);
    heap_caps_free(fifo);
    lock = NULL;
    tx = rx = NULL;
    fifo = NULL;
    return err;
}

esp_err_t audio_play(const int16_t *pcm, size_t samples, unsigned volume)
{
    if (!worker) return ESP_ERR_INVALID_STATE;
    if (!pcm || !samples || samples > AUDIO_RATE_HZ || volume > 100) return ESP_ERR_INVALID_ARG;
    if (!volume) {
        audio_stop();
        return ESP_OK;
    }
    if (xSemaphoreTake(lock, pdMS_TO_TICKS(20)) != pdTRUE) return ESP_ERR_TIMEOUT;
    esp_err_t err = ESP_OK;
    if (recording || rx_active) {
        err = ESP_ERR_INVALID_STATE;
    } else if (samples > AUDIO_RATE_HZ - queued) {
        err = ESP_ERR_TIMEOUT;
    } else {
        for (size_t i = 0; i < samples; i++) {
            fifo[(head + queued + i) % AUDIO_RATE_HZ] = pcm[i] * (int)volume / 100;
        }
        queued += samples;
    }
    xSemaphoreGive(lock);
    if (err == ESP_OK) xTaskNotifyGive(worker);
    return err;
}

void audio_stop(void)
{
    if (!worker) return;
    xSemaphoreTake(lock, portMAX_DELAY);
    clear_output();
    xSemaphoreGive(lock);
}

bool audio_microphone_ready(void)
{
    return worker && rx;
}

esp_err_t audio_ptt_start(void)
{
    if (!worker || !rx) return ESP_ERR_NOT_SUPPORTED;
    xSemaphoreTake(lock, portMAX_DELAY);
    esp_err_t err = ESP_ERR_INVALID_STATE;
    if (!recording && !rx_active) {
        clear_output();
        if (!amp_enabled) {
            recording = heap_caps_malloc(AUDIO_PTT_MAX_SAMPLES * sizeof(*recording),
                                         MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
            err = recording ? i2s_channel_enable(rx) : ESP_ERR_NO_MEM;
            if (err == ESP_OK) {
                deadline_us = esp_timer_get_time() + 10000000;
                rx_active = true;
            } else {
                erase_recording();
            }
        }
    }
    xSemaphoreGive(lock);
    if (err == ESP_OK) xTaskNotifyGive(worker);
    return err;
}

size_t audio_ptt_finish(int16_t *out, size_t capacity_samples)
{
    if (!worker) return 0;
    xSemaphoreTake(lock, portMAX_DELAY);
    size_t result = 0;
    if (stop_mic() == ESP_OK && out && captured && captured <= capacity_samples) {
        result = captured;
        memcpy(out, recording, captured * sizeof(*out));
    }
    erase_recording();
    xSemaphoreGive(lock);
    return result;
}

void audio_ptt_cancel(void)
{
    audio_ptt_finish(NULL, 0);
}
