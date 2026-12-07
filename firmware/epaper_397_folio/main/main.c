#include <inttypes.h>
#include "esp_rom_crc.h"
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include "driver/gpio.h"
#include "driver/usb_serial_jtag.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "epaper_port.h"
#include "saved.h"
#include "motion.h"
#include "folio_wifi.h"
#include "esp_system.h"
#include "panel_power.h"


extern const uint8_t codex[] asm("_binary_p0_raw_start");
extern const uint8_t grok[] asm("_binary_p1_raw_start");
extern const uint8_t claude[] asm("_binary_p2_raw_start");
extern const uint8_t muse[] asm("_binary_p3_raw_start");
static const uint8_t *const pages[] = {codex, grok, claude, muse};
static const char *const names[] = {"Codex", "Grok Bot", "Claude Code", "Muse"};
static QueueHandle_t button_queue;
static unsigned page, partials;
static const char *sync_status;
static bool awaiting_sync, shown_expired;
static int64_t clock_offset;

static bool expired(void) {
    return page < 3 && clock_offset && saved_expired(page, clock_offset + esp_timer_get_time()/1000000);
}
static uint8_t *frame;

static void report(const char *source) {
    char msg[100];
    int len = snprintf(msg, sizeof(msg), "FOLIO 1.5.0 %s page=%u name=%s\n",
                       source, page + 1, names[page]);
    usb_serial_jtag_write_bytes(msg, len, pdMS_TO_TICKS(10));
}

static void draw(bool full,const char *source);
#define ACTIVE_PAGES 3
#define TILE_ROWS 384
#define TILE_STRIDE 46
#define TILE_BYTES (TILE_ROWS * TILE_STRIDE)
static uint8_t tiles[ACTIVE_PAGES][TILE_BYTES], incoming[TILE_BYTES];
static bool valid[ACTIVE_PAGES];
static uint32_t checksums[ACTIVE_PAGES];
static int64_t last_seen[ACTIVE_PAGES];

static bool receive_exact(void *dest, size_t length) {
    uint8_t *pos = dest;
    const int64_t deadline = esp_timer_get_time() + 2000000;
    while (length && esp_timer_get_time() < deadline) {
        int n = usb_serial_jtag_read_bytes(pos, length, pdMS_TO_TICKS(25));
        if (n > 0) { pos += n; length -= n; }
    }
    return length == 0;
}

static void receive_saved(void) {
    uint32_t header[2];
    reading_t r;
    if (!receive_exact(header,sizeof(header)) || !receive_exact(&r,sizeof(r))) return;
    if (header[0]>=READING_COUNT || esp_rom_crc32_le(0,(uint8_t *)&r,sizeof(r))!=header[1]) return;
    if (saved_epoch(header[0])>r.epoch) {
        char older[32];
        int n=snprintf(older,sizeof(older),"OLDER %u\n",(unsigned)header[0]);
        usb_serial_jtag_write_bytes(older,n,pdMS_TO_TICKS(50));
        return;
    }
    bool changed = !saved_matches(header[0], &r);
    if (!saved_put(header[0],&r)) return;
    if (changed && header[0] == FABLE_RECORD && page == 2) draw(false, "fable");
    char msg[64];
    int n=snprintf(msg,sizeof(msg),"SAVED %u %08" PRIx32 "\n",(unsigned)header[0],header[1]);
    usb_serial_jtag_write_bytes(msg,n,pdMS_TO_TICKS(50));
}

static void go_offline(unsigned i) {
    if (i>=ACTIVE_PAGES || !valid[i]) return;
    valid[i]=false;
    if (page==i) draw(false,"saved");
}

static void cache_status(void) {
    int battery = -1;
    panel_battery_present(&battery);
    char msg[150];
    int n=snprintf(msg,sizeof(msg),"CACHE %lu %lu %lu page=%u live=%d battery=%d min_heap=%u wifi_stack_free=%u fable=%lu\n",
                   (unsigned long)saved_epoch(0),(unsigned long)saved_epoch(1),(unsigned long)saved_epoch(2),
                   page+1,page<3 && valid[page],battery,
                   (unsigned)esp_get_minimum_free_heap_size(), folio_wifi_stack_free(), (unsigned long)saved_epoch(FABLE_RECORD));
    usb_serial_jtag_write_bytes(msg,n,pdMS_TO_TICKS(50));
}

static void receive_tile(void) {
    // Four little-endian uint32 fields after the start byte.
    uint32_t hdr[4];
    if (!receive_exact(hdr, sizeof(hdr)) || hdr[0] != 0x324c4f46 ||
        hdr[1] >= ACTIVE_PAGES || hdr[2] != TILE_BYTES) return;
    unsigned i = hdr[1];
    for (size_t offset=0; offset<TILE_BYTES; offset+=512) {
        usb_serial_jtag_write_bytes("NEXT\n",5,pdMS_TO_TICKS(100));
        size_t size=TILE_BYTES-offset;
        if (size>512) size=512;
        if (!receive_exact(incoming+offset,size)) return;
    }
    uint32_t crc = esp_rom_crc32_le(0, incoming, TILE_BYTES);
    if (crc != hdr[3]) return;
    bool changed = !valid[i] || checksums[i] != crc;
    if (changed) memcpy(tiles[i], incoming, TILE_BYTES);
    valid[i] = true;
    checksums[i] = crc;
    last_seen[i] = esp_timer_get_time();
    if (i == page && changed) draw(false, "feed");
    char line[80];
    int n = snprintf(line,sizeof(line),"TILE %u %08" PRIx32 " page=%u\n",i,crc,page+1);
    usb_serial_jtag_write_bytes(line,n,pdMS_TO_TICKS(50));
}

static void draw(bool full, const char *source) {
    memcpy(frame, pages[page], EPD_WIDTH * EPD_HEIGHT / 8);
    if (page < ACTIVE_PAGES && valid[page]) {
        for (unsigned row = 0; row < TILE_ROWS; ++row)
            memcpy(frame + (row + 64) * 100 + 4, tiles[page] + row * TILE_STRIDE, TILE_STRIDE);
    }
    else if (page < ACTIVE_PAGES) saved_draw(page, frame);
    if (page == 2 && saved_epoch(2))
        saved_claude(frame, clock_offset ? clock_offset + esp_timer_get_time()/1000000 : 0);
    motion_apply(frame);
    shown_expired = expired();
    if (sync_status) saved_status(frame, sync_status);
    else if (shown_expired) saved_status(frame, "WINDOW ENDED");
    if (full || (partials >= 6 && !motion_pose() && strcmp(source,"pose") != 0)) {
        EPD_Init();
        EPD_Display_Base(frame);
        partials = 0;
    } else {
        EPD_Display_Partial(frame, 0, 0, EPD_WIDTH, EPD_HEIGHT);
        ++partials;
    }
    report(source);
    if (!strcmp(source,"pose")) {
        char msg[72];
        int n=snprintf(msg,sizeof(msg),"MOTION page=%u pose=%u\n",page+1,motion_pose());
        usb_serial_jtag_write_bytes(msg,n,pdMS_TO_TICKS(10));
    }
}

static void buttons(void *unused) {
    // Rotating the enclosure swaps the rocker's physical up/down directions.
    const gpio_num_t pins[] = {GPIO_NUM_6, GPIO_NUM_5, GPIO_NUM_4};
    const gpio_config_t config = {
        .pin_bit_mask = (1ULL << 4) | (1ULL << 5) | (1ULL << 6),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
    };
    ESP_ERROR_CHECK(gpio_config(&config));
    unsigned counts[3] = {0};
    bool held[3] = {false};
    while (true) {
        for (int i = 0; i < 3; i++) {
            if (gpio_get_level(pins[i])) {
                if (i == 1 && held[i] && counts[i] < 50) xQueueSend(button_queue, &i, 0);
                counts[i] = 0;
                held[i] = false;
            } else {
                if (counts[i] < 51) counts[i]++;
                if (i == 1 && counts[i] == 50) {
                    int sync = 3;
                    xQueueSend(button_queue, &sync, 0);
                }
                if (counts[i] == 3 && !held[i]) {
                    held[i] = true;
                    if (i != 1) xQueueSend(button_queue, &i, 0);
                }
            }
        }
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}


static void navigate(bool forward, const char *source) {
    sync_status = NULL;
    awaiting_sync = false;
    page = (page + (forward ? 1 : 3)) % 4;
    motion_start(page,forward);
    draw(false, source);
    motion_schedule();
}

void app_main(void) {
    usb_serial_jtag_driver_config_t usb = {.rx_buffer_size=4096, .tx_buffer_size=1024};
    ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&usb));
    button_queue = xQueueCreate(12, sizeof(int));
    frame = heap_caps_malloc(EPD_WIDTH * EPD_HEIGHT / 8, MALLOC_CAP_8BIT);
    assert(frame && button_queue);
    epaper_port_init();
    ESP_ERROR_CHECK(panel_power_init());
    saved_init();
    // Hold the centre during power-up to recover even if radio startup fails.
    gpio_config_t centre = {.pin_bit_mask = 1ULL << 5, .mode = GPIO_MODE_INPUT,
                            .pull_up_en = GPIO_PULLUP_ENABLE};
    ESP_ERROR_CHECK(gpio_config(&centre));
    if (gpio_get_level(GPIO_NUM_5)) folio_wifi_start();
    xTaskCreate(buttons, "rocker", 3072, NULL, 3, NULL);
    draw(true, "boot");
    for (;;) {
        int event;
        if (xQueueReceive(button_queue, &event, pdMS_TO_TICKS(20)) == pdTRUE) {
            if (event == 3) {
                awaiting_sync = folio_wifi_now();
                sync_status = awaiting_sync ? "SYNCING" : "WI-FI OFF";
                draw(false, "sync");
            }
            else if (event != 1) {
                navigate(event == 2, "rocker");
            } else if (page != 0) {
                sync_status = NULL;
                awaiting_sync = false;
                page = 0;
                motion_start(page, false);
                draw(false, "rocker");
                motion_schedule();
            }
        }
        uint8_t c;
        if (usb_serial_jtag_read_bytes(&c, 1, 0) == 1) {
            if (c == 'W') {
                const char msg[] = "FOLIO WIFI 1 READY\n";
                usb_serial_jtag_write_bytes(msg, sizeof(msg)-1, pdMS_TO_TICKS(100));
            }
            if (c == '!') {
                char action[6];
                if (receive_exact(action, sizeof(action))) {
                    if (!memcmp(action, "UNPAIR", 6) && folio_unpair()) {
                        const char msg[] = "FOLIO UNPAIRED\n";
                        usb_serial_jtag_write_bytes(msg, sizeof(msg)-1, pdMS_TO_TICKS(100));
                        vTaskDelay(pdMS_TO_TICKS(250));
                        esp_restart();
                    }
                    unsigned i = (uint8_t)action[5];
                    if (!memcmp(action, "CLEAR", 5) && i < ACTIVE_PAGES && saved_clear(i)) {
                        valid[i] = false;
                        if (page == i) draw(false, "cleared");
                        const char msg[] = "FOLIO CLEARED\n";
                        usb_serial_jtag_write_bytes(msg, sizeof(msg)-1, pdMS_TO_TICKS(100));
                    }
                }
            }
            if (c == 'K') {
                wifi_pair_t pair;
                uint32_t crc;
                if (receive_exact(&pair, sizeof(pair)) && receive_exact(&crc, sizeof(crc)) &&
                    esp_rom_crc32_le(0, (const uint8_t *)&pair, sizeof(pair)) == crc && folio_pair(&pair)) {
                    const char msg[] = "FOLIO WIFI SAVED\n";
                    usb_serial_jtag_write_bytes(msg, sizeof(msg)-1, pdMS_TO_TICKS(100));
                    vTaskDelay(pdMS_TO_TICKS(250));
                    esp_restart();
                }
            }
            if (c == 'S') receive_saved();
            if (c == 'C') cache_status();
            if (c >= '0' && c <= '2') go_offline(c-'0');
            if (c == '~') receive_tile();
            if (c == '?') report("status");
            if (c == '>' || c == '<') navigate(c == '>', "usb");
        }
        for (unsigned i=0; i<ACTIVE_PAGES; ++i) {
            if (valid[i] && (!usb_serial_jtag_is_connected() || esp_timer_get_time()-last_seen[i] > 100000000)) go_offline(i);
        }
        wifi_snapshot_t snapshot;
        if (folio_wifi_receive(&snapshot)) {
            if (snapshot.now) clock_offset = (int64_t)snapshot.now - esp_timer_get_time()/1000000;
            bool redraw = awaiting_sync;
            bool current = false;
            for (unsigned i = 0; i < READING_COUNT; ++i) {
                const reading_t *r = &snapshot.readings[i];
                if (!r->epoch || r->epoch > (uint64_t)snapshot.now + 90 || r->epoch < saved_epoch(i)) continue;
                bool changed = !saved_matches(i, r);
                if (changed && !saved_put(i, r)) continue;
                if (page == 2 && (i == 2 || i == FABLE_RECORD)) redraw |= changed;
                if (i < ACTIVE_PAGES && i == page) {
                    current = true;
                    redraw |= changed && !valid[i];
                }
            }
            if (awaiting_sync) {
                sync_status = !snapshot.magic[0] ? "NO CONNECTION" :
                              page == 3 ? "BRIDGE ONLINE" :
                              expired() ? "WINDOW ENDED" : current ? "SYNCED" : "NO NEW READING";
                awaiting_sync = false;
            } else if (sync_status) {
                sync_status = NULL;
                redraw = true;
            }
            if (redraw) draw(false, "wifi");
        }
        if (shown_expired != expired()) {
            sync_status = NULL;
            draw(false, "window");
        }
        if (motion_advance()) {
            draw(false,"pose");
            motion_schedule();
        }
    }
}
