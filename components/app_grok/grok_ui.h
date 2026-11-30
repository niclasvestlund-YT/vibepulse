#pragma once
#include "lvgl.h"
#include <stdbool.h>

typedef struct {
    bool present;
    unsigned percent;
    const char *reset_text;
} grok_quota_window_t;

typedef struct {
    grok_quota_window_t session;
    grok_quota_window_t week;
} grok_quota_t;

typedef enum { GROK_QUOTA_CLAUDE, GROK_QUOTA_CODEX, GROK_QUOTA_GROK } grok_quota_provider_t;

/* NULL clears both windows; absent windows ignore their other fields. */
void grok_ui_set_quota(grok_quota_provider_t provider, const grok_quota_t *quota);
void grok_ui_create(lv_obj_t *screen);
void grok_ui_set_action(void (*action)(void));
void grok_ui_voice_update(const char *state, const char *transcript, const char *reply);
