#include "saved.h"
#include <stdio.h>
#include <string.h>
#include "nvs_flash.h"
#include "nvs.h"
#include "esp_rom_crc.h"

typedef struct { uint16_t offset; uint8_t width; } glyph_t;
typedef struct { const char *chars; const glyph_t *glyphs; const uint8_t *bits; unsigned height; } face_t;
#include "saved_fonts.h"

extern const uint8_t codex_background[] asm("_binary_codex_saved_raw_start");
static const char *keys[] = {"codex","grok","claude","fable"};
static nvs_handle_t store;
static reading_t records[READING_COUNT];

static bool sane(const reading_t *r) {
    return r->epoch && r->percent<=100 && memchr(r->window,0,sizeof(r->window)) &&
           memchr(r->reset,0,sizeof(r->reset)) && memchr(r->measured,0,sizeof(r->measured));
}
void saved_init(void) {
    ESP_ERROR_CHECK(nvs_flash_init());
    ESP_ERROR_CHECK(nvs_open("folio_saved", NVS_READWRITE, &store));
    for (unsigned i=0;i<READING_COUNT;++i) {
        size_t n=sizeof(reading_t);
        reading_t r;
        if (nvs_get_blob(store,keys[i],&r,&n)==ESP_OK && n==sizeof(r) && sane(&r)) records[i]=r;
    }
}
uint32_t saved_epoch(unsigned i) { return i<READING_COUNT ? records[i].epoch : 0; }

bool saved_matches(unsigned i, const reading_t *r) {
    return i < READING_COUNT && memcmp(r, &records[i], sizeof(*r)) == 0;
}

bool saved_put(unsigned i,const reading_t *r) {
    if (i>=READING_COUNT || !sane(r)) return false;
    if (memcmp(r,&records[i],sizeof(*r))==0) return true;
    if (nvs_set_blob(store,keys[i],r,sizeof(*r))!=ESP_OK || nvs_commit(store)!=ESP_OK) return false;
    records[i]=*r;
    return true;
}

static void pixel(uint8_t *frame,unsigned x,unsigned y) {
    if (x>=800 || y>=480) return;
    unsigned pos=(479-y)*800+799-x;
    frame[pos/8] &= ~(0x80u>>(pos%8));
}
static unsigned text(uint8_t *frame,const face_t *face,unsigned x,unsigned y,const char *str) {
    unsigned width=0;
    for (;*str;str++) {
        const char *ch=strchr(face->chars,*str);
        if (!ch) continue;
        glyph_t g=face->glyphs[ch-face->chars];
        unsigned stride=(g.width+7)/8;
        if (frame) for (unsigned row=0;row<face->height;++row)
            for (unsigned col=0;col<g.width;++col)
                if (face->bits[g.offset+row*stride+col/8] & (0x80u>>(col%8)))
                    pixel(frame,x+width+col,y+row);
        width+=g.width;
    }
    return width;
}
void saved_draw(unsigned i,uint8_t *frame) {
    if (!saved_epoch(i)) return;
    const reading_t *r=&records[i];
    const uint8_t *tile = codex_background;
    for (unsigned row=0;row<384;++row) memcpy(frame+(row+64)*100+4,tile+row*46,46);
    text(frame,&label,416,49,r->window);
    char value[8];snprintf(value,sizeof(value),"%u%%",r->percent);
    text(frame,&large,410,78,value);
    for (unsigned y=203;y<210;++y)
        for (unsigned x=419;x<419+(332*r->percent+50)/100;++x) pixel(frame,x,y);
    text(frame,&date36,414,294,r->reset);
    text(frame,&date36,414,376,r->measured);
}

bool saved_expired(unsigned i, uint64_t now) {
    if (!saved_epoch(i)) return false;
    const uint8_t *d = records[i].reset_delta;
    uint32_t delta = d[0] | ((uint32_t)d[1] << 8) | ((uint32_t)d[2] << 16);
    return delta && now >= (uint64_t)records[i].epoch + delta;
}

bool saved_clear(unsigned i) {
    if (i >= READING_COUNT) return false;
    esp_err_t err = nvs_erase_key(store, keys[i]);
    if ((err != ESP_OK && err != ESP_ERR_NVS_NOT_FOUND) || nvs_commit(store) != ESP_OK) return false;
    memset(&records[i], 0, sizeof(records[i]));
    return true;
}

void saved_status(uint8_t *frame, const char *status) {
    for (unsigned y = 445; y < 475; ++y)
        memset(frame + (479 - y) * 100 + 3, 0xff, 46);
    text(frame, &label, 416, 447, status);
}

// The portrait and footer remain in the page raster. The right column occupies
// bytes 4..49 in the panel's rotated framebuffer.
void saved_claude(uint8_t *frame, uint64_t now) {
    const reading_t *total = &records[2], *fable = &records[FABLE_RECORD];
    for (unsigned y = 32; y < 416; ++y)
        memset(frame + (479-y)*100 + 4, 0xff, 46);
    const unsigned x = 415, width = 336;
    text(frame, &label, x, 36, "WEEKLY QUOTA USED");
    char pct[8];
    snprintf(pct, sizeof(pct), "%u%%", total->percent);
    text(frame, &large, x-4, 58, pct);
    for (unsigned dx = 0; dx < width; ++dx) {
        pixel(frame, x+dx, 160);
        if (dx*100 < width*total->percent)
            for (unsigned y = 154; y < 160; ++y) pixel(frame, x+dx, y);
    }
    char line[64];
    snprintf(line, sizeof(line), "Resets  %s", total->reset);
    text(frame, &label, x, 166, line);
    text(frame, &label, x, 216, "FABLE");
    if (fable->epoch) {
        snprintf(pct, sizeof(pct), "%u%%", fable->percent);
        text(frame, &label, x+width-text(NULL,&label,0,0,pct), 216, pct);
        for (unsigned dx = 0; dx < width; ++dx) {
            pixel(frame, x+dx, 254);
            if (dx*100 < width*fable->percent)
                for (unsigned y = 250; y < 254; ++y) pixel(frame, x+dx, y);
        }
        snprintf(line, sizeof(line), "%s  %s", saved_expired(FABLE_RECORD, now) ? "Ended" : "Resets", fable->reset);
        text(frame, &label, x, 261, line);
    } else {
        text(frame, &label, x, 253, "Waiting for Fable data");
    }
    text(frame, &label, x, 330, "LAST READING");
    text(frame, &date36, x, 361, total->measured);
}
