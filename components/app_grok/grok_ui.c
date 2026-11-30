#include "grok_ui.h"
#include <stdio.h>
#include <string.h>

LV_FONT_DECLARE(grok_inter_18);
LV_FONT_DECLARE(grok_inter_24);
LV_FONT_DECLARE(grok_inter_28);
LV_FONT_DECLARE(grok_inter_46);
LV_IMAGE_DECLARE(grok_avatar);

static lv_obj_t *quota_value[3][2], *quota_reset[3][2];
static lv_obj_t *status_label;
static lv_obj_t *diagnostics;
static unsigned touch_count;
static lv_obj_t *transcript_label, *reply_label, *talk_button, *talk_label;
static void (*talk_action)(void);

void grok_ui_set_action(void (*action)(void)) { talk_action = action; }

void grok_ui_voice_update(const char *state, const char *transcript, const char *reply) {
    if (!status_label) return;
    lv_label_set_text(status_label, state);
    lv_label_set_text(transcript_label, transcript);
    lv_label_set_text(reply_label, reply);
    bool busy = !strcmp(state, "Listening") || !strcmp(state, "Thinking") || !strcmp(state, "Speaking");
    if (busy) lv_obj_add_state(talk_button, LV_STATE_DISABLED);
    else lv_obj_remove_state(talk_button, LV_STATE_DISABLED);
    lv_label_set_text(talk_label, busy ? state : "Ask my bot team");
}

static lv_obj_t *text(lv_obj_t *parent, const char *value, int x, int y,
                      const lv_font_t *font, uint32_t color) {
    lv_obj_t *o = lv_label_create(parent);
    lv_obj_set_style_text_font(o, font, 0);
    lv_obj_set_style_text_color(o, lv_color_hex(color), 0);
    lv_label_set_text(o, value);
    lv_obj_set_pos(o, x, y);
    return o;
}

void grok_ui_set_quota(grok_quota_provider_t provider, const grok_quota_t *quota) {
    if ((unsigned)provider >= 3 || !quota_value[provider][0]) return;
    for (int i = 0; i < 2; ++i) {
        const grok_quota_window_t *window = quota ? (i ? &quota->week : &quota->session) : NULL;
        if (window && window->present) {
            char value[16];
            snprintf(value, sizeof(value), "%u%%", window->percent);
            lv_label_set_text(quota_value[provider][i], value);
            lv_obj_set_style_text_color(quota_value[provider][i], lv_color_hex(0xf5f5f5), 0);
            lv_label_set_text(quota_reset[provider][i], window->reset_text ? window->reset_text : "");
        } else {
            lv_label_set_text(quota_value[provider][i], "Unavailable");
            lv_obj_set_style_text_color(quota_value[provider][i], lv_color_hex(0x999999), 0);
            lv_label_set_text(quota_reset[provider][i], "");
        }
    }
}

static void line(lv_obj_t *parent, int x, int y, int w, int h) {
    lv_obj_t *o = lv_obj_create(parent);
    lv_obj_remove_style_all(o);
    lv_obj_set_pos(o, x, y);
    lv_obj_set_size(o, w, h);
    lv_obj_set_style_bg_color(o, lv_color_hex(0x292929), 0);
    lv_obj_set_style_bg_opa(o, LV_OPA_COVER, 0);
}

static void open_bot(lv_event_t *event) {
    (void)event;
    if (talk_action) talk_action();
    else lv_label_set_text(status_label, "Voice bridge not configured");
}

static void corner_pressed(lv_event_t *event) {
    lv_obj_t *button = lv_event_get_target_obj(event);
    lv_obj_set_style_bg_color(button, lv_color_hex(0x335840), 0);
    ++touch_count;
    char value[80];
    snprintf(value, sizeof(value), "Touch received: %u", touch_count);
    lv_label_set_text(lv_obj_get_child(button, 0), value);
}

static void close_diagnostics(lv_event_t *event) {
    (void)event;
    lv_obj_delete(diagnostics);
    diagnostics = NULL;
}

static void show_diagnostics(lv_event_t *event) {
    (void)event;
    if (diagnostics) return;
    diagnostics = lv_obj_create(lv_screen_active());
    lv_obj_remove_style_all(diagnostics);
    lv_obj_set_size(diagnostics, 1024, 600);
    lv_obj_set_style_bg_color(diagnostics, lv_color_hex(0x090909), 0);
    lv_obj_set_style_bg_opa(diagnostics, LV_OPA_COVER, 0);
    text(diagnostics, "Touch check", 400, 210, &grok_inter_28, 0xffffff);
    text(diagnostics, "Tap each corner. All four should respond.", 282, 258,
         &grok_inter_18, 0xb5b5b5);
    const int xy[4][2] = {{20,20},{784,20},{20,490},{784,490}};
    const char *names[] = {"Top left", "Top right", "Bottom left", "Bottom right"};
    for (int i=0; i<4; ++i) {
        lv_obj_t *b = lv_button_create(diagnostics);
        lv_obj_set_pos(b, xy[i][0], xy[i][1]);
        lv_obj_set_size(b, 220, 90);
        lv_obj_set_style_bg_color(b, lv_color_hex(0x292929), 0);
        lv_obj_t *label = text(b, names[i], 0, 0, &grok_inter_18, 0xffffff);
        lv_obj_center(label);
        lv_obj_add_event_cb(b, corner_pressed, LV_EVENT_CLICKED, NULL);
    }
    lv_obj_t *done = lv_button_create(diagnostics);
    lv_obj_set_size(done, 150, 60);
    lv_obj_set_pos(done, 437, 315);
    lv_obj_set_style_bg_color(done, lv_color_hex(0xeeeeee), 0);
    lv_obj_center(text(done, "Done", 0, 0, &grok_inter_24, 0x090909));
    lv_obj_add_event_cb(done, close_diagnostics, LV_EVENT_CLICKED, NULL);
}

void grok_ui_create(lv_obj_t *screen) {
    lv_obj_remove_flag(screen, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_style_bg_color(screen, lv_color_hex(0x090909), 0);
    text(screen, "VibePulse", 32, 25, &grok_inter_24, 0xf5f5f5);
    lv_obj_t *settings = lv_button_create(screen);
    lv_obj_remove_style_all(settings);
    lv_obj_set_size(settings, 60, 60);
    lv_obj_set_pos(settings, 934, 10);
    lv_obj_center(text(settings, LV_SYMBOL_SETTINGS, 0, 0,
                       &lv_font_montserrat_28, 0xeeeeee));
    lv_obj_add_event_cb(settings, show_diagnostics, LV_EVENT_CLICKED, NULL);
    line(screen, 0, 80, 1024, 1);
    line(screen, 341, 81, 1, 519);
    line(screen, 682, 81, 1, 519);

    const char *names[] = {"Claude Code", "Codex", "Grok"};
    for (int col = 0; col < 3; ++col) {
        int x = col * 341 + 32;
        text(screen, names[col], x, 112, &grok_inter_28, 0xf5f5f5);
        for (int row = 0; row < 2; ++row) {
            int y = 185 + row * 125;
            text(screen, row ? "Week" : "Session", x, y, &grok_inter_18, 0xb5b5b5);
            quota_value[col][row] = text(screen, "Unavailable", x, y + 33, &grok_inter_24, 0x999999);
            quota_reset[col][row] = text(screen, "", x, y + 67, &grok_inter_18, 0xb5b5b5);
            lv_obj_set_width(quota_reset[col][row], 277);
            lv_label_set_long_mode(quota_reset[col][row], LV_LABEL_LONG_MODE_DOTS);
        }
    }
    status_label = text(screen, "Tap to talk", 714, 438, &grok_inter_18, 0xb5b5b5);
    lv_obj_set_width(status_label, 278);
    lv_label_set_long_mode(status_label, LV_LABEL_LONG_MODE_DOTS);
    talk_button = lv_button_create(screen);
    lv_obj_set_pos(talk_button, 714, 468);
    lv_obj_set_size(talk_button, 245, 48);
    lv_obj_set_style_radius(talk_button, 24, 0);
    lv_obj_set_style_bg_color(talk_button, lv_color_hex(0xf4f4f4), 0);
    lv_obj_set_style_shadow_width(talk_button, 0, 0);
    talk_label = text(talk_button, "Ask my bot team", 0, 0, &grok_inter_18, 0x090909);
    lv_obj_center(talk_label);
    lv_obj_add_event_cb(talk_button, open_bot, LV_EVENT_CLICKED, NULL);
    transcript_label = text(screen, "", 714, 527, &grok_inter_18, 0xb5b5b5);
    lv_obj_set_size(transcript_label, 278, 25);
    lv_label_set_long_mode(transcript_label, LV_LABEL_LONG_MODE_DOTS);
    reply_label = text(screen, "", 714, 557, &grok_inter_18, 0xf5f5f5);
    lv_obj_set_size(reply_label, 278, 25);
    lv_label_set_long_mode(reply_label, LV_LABEL_LONG_MODE_DOTS);
}
