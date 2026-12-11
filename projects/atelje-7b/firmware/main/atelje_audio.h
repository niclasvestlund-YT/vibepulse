#pragma once

#include <math.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdbool.h>

#include "bsp/esp-bsp.h"
#include "esp_codec_dev.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

enum { ATELJE_AUDIO_HZ = 16000, ATELJE_KNOCK_FRAMES = 1408 };
static _Atomic(TaskHandle_t) atelje_audio_task;
static atomic_uint atelje_audio_started;
static atomic_uint atelje_written, atelje_errors;
static portMUX_TYPE atelje_lease_lock = portMUX_INITIALIZER_UNLOCKED;
static int64_t atelje_expires_us;
static uint32_t atelje_generation, atelje_pending, atelje_requested;

static uint32_t atelje_audio_writes(void) { return atomic_load(&atelje_written); }
static uint32_t atelje_audio_errors(void) { return atomic_load(&atelje_errors); }

// ttl_ms is relative. Revoke with zero before replacing an event or muting the panel.
static void atelje_audio_lease(uint32_t ttl_ms)
{
    portENTER_CRITICAL(&atelje_lease_lock);
    const int64_t now = esp_timer_get_time();
    if (ttl_ms && now >= atelje_expires_us) {
        if (++atelje_generation == 0) ++atelje_generation;
        atelje_requested = 0;
    }
    if (!ttl_ms) atelje_pending = 0;
    atelje_expires_us = ttl_ms ? now + (int64_t)ttl_ms * 1000 : 0;
    portEXIT_CRITICAL(&atelje_lease_lock);
}

static bool atelje_audio_can_play(uint32_t ticket)
{
    portENTER_CRITICAL(&atelje_lease_lock);
    const bool valid = ticket && ticket == atelje_generation && esp_timer_get_time() < atelje_expires_us;
    portEXIT_CRITICAL(&atelje_lease_lock);
    return valid;
}

// One soft wooden tap. Duplicate the same samples into both I2S slots for the mono DAC.
static int16_t atelje_knock_sample(unsigned frame)
{
    const float t = (float)frame / ATELJE_AUDIO_HZ;
    const float phase = 6.28318530718f * t;
    const float attack = fminf(1.0f, (float)frame / 48.0f);
    const float tail = fminf(1.0f, (float)(ATELJE_KNOCK_FRAMES - 1 - frame) / 128.0f);
    const float body = 0.76f * expf(-58.0f * t) * sinf(510.0f * phase);
    const float rim = 0.34f * expf(-133.0f * t) * sinf(1220.0f * phase);
    return (int16_t)(14500.0f * attack * tail * (body + rim));
}

static bool atelje_open_speaker(esp_codec_dev_handle_t *slot)
{
    // Keep the BSP-created handle across a failed open. Only the worker touches the codec.
    if (!*slot) *slot = bsp_audio_codec_speaker_init();
    esp_codec_dev_handle_t speaker = *slot;
    if (!speaker) return false;
    esp_codec_dev_sample_info_t format = {
        .sample_rate = ATELJE_AUDIO_HZ, .channel = 2, .bits_per_sample = 16,
    };
    int16_t silence[128] = {0};
    // BSP has opened the ES8311 control interface. codec_dev 1.5.11 reapplies these
    // settings after enabling the amplifier and I2S stream inside esp_codec_dev_open.
    if (esp_codec_dev_set_out_vol(speaker, 0) != ESP_CODEC_DEV_OK ||
        esp_codec_dev_set_out_mute(speaker, true) != ESP_CODEC_DEV_OK ||
        esp_codec_dev_open(speaker, &format) != ESP_CODEC_DEV_OK ||
        esp_codec_dev_write(speaker, silence, sizeof(silence)) != ESP_CODEC_DEV_OK) return false;
    vTaskDelay(pdMS_TO_TICKS(40));
    return esp_codec_dev_set_out_vol(speaker, 52) == ESP_CODEC_DEV_OK &&
           esp_codec_dev_set_out_mute(speaker, false) == ESP_CODEC_DEV_OK;
}

static void atelje_audio_worker(void *unused)
{
    esp_codec_dev_handle_t speaker = NULL;
    bool ready = false;
    static int16_t pcm[ATELJE_KNOCK_FRAMES][2];
    for (unsigned i = 0; i < ATELJE_KNOCK_FRAMES; ++i) {
        pcm[i][0] = pcm[i][1] = atelje_knock_sample(i);
    }
    for (;;) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        portENTER_CRITICAL(&atelje_lease_lock);
        const uint32_t ticket = atelje_pending;
        atelje_pending = 0;
        portEXIT_CRITICAL(&atelje_lease_lock);
        if (!atelje_audio_can_play(ticket)) continue;
        if (!ready) ready = atelje_open_speaker(&speaker);
        if (ready) {
            // The lease may expire or be revoked while the amp settles.
            if (!atelje_audio_can_play(ticket)) continue;
            if (esp_codec_dev_write(speaker, pcm, sizeof(pcm)) == ESP_CODEC_DEV_OK) {
                atomic_fetch_add(&atelje_written, 1u);
                continue;
            }
        }
        atomic_fetch_add(&atelje_errors, 1u);
        ESP_LOGW("atelje_audio", "%s failed", ready ? "Knock write" : "Speaker initialization");
        if (speaker) esp_codec_dev_close(speaker);
        ready = false;  // A new request can retry. No timer replays a failed cue.
    }
}

// Start from app_main after the display has initialized the shared I2C bus.
static void atelje_audio_init(void)
{
    if (atomic_exchange(&atelje_audio_started, 1u)) return;
    TaskHandle_t task = NULL;
    if (xTaskCreate(atelje_audio_worker, "atelje_knock", 4096, NULL, 3, &task) == pdPASS) {
        atomic_store(&atelje_audio_task, task);
    } else {
        atomic_fetch_add(&atelje_errors, 1u);
        ESP_LOGW("atelje_audio", "Audio task unavailable");
        atomic_store(&atelje_audio_started, 0u);
    }
}

// For a task-context event handler. No allocation, bus access or waits on the caller's task.
static bool atelje_audio_knock(void)
{
    TaskHandle_t task = atomic_load(&atelje_audio_task);
    if (!task) return false;
    portENTER_CRITICAL(&atelje_lease_lock);
    const bool queue = atelje_generation != atelje_requested && esp_timer_get_time() < atelje_expires_us;
    if (queue) atelje_pending = atelje_requested = atelje_generation;
    portEXIT_CRITICAL(&atelje_lease_lock);
    if (queue) xTaskNotifyGive(task);
    return queue;
}
