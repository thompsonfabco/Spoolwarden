#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

// All lengths are samples of mono signed PCM16 at 16 kHz.
#define AUDIO_RATE_HZ 16000
#define AUDIO_PTT_MAX_SAMPLES (10 * AUDIO_RATE_HZ)
esp_err_t audio_init(void);
// Copy into a 1 s FIFO, with a 20 ms lock timeout on playback.
// Retry ESP_ERR_TIMEOUT, drop other errors.
esp_err_t audio_play(const int16_t *pcm, size_t samples, unsigned volume);
void audio_stop(void);

// A press enables the PDM receiver. Release copies the recording and erases
// the staging buffer. Cancel, insufficient capacity or input error discards it.
bool audio_microphone_ready(void);
esp_err_t audio_ptt_start(void);
size_t audio_ptt_finish(int16_t *out, size_t capacity_samples);
void audio_ptt_cancel(void);

#ifdef __cplusplus
}
#endif
