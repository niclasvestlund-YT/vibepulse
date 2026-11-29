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
static const char *keys[] = {"codex","grok","claude"};
static nvs_handle_t store;
static reading_t records[3];

static bool sane(const reading_t *r) {
    return r->epoch && r->percent<=100 && memchr(r->window,0,sizeof(r->window)) &&
           memchr(r->reset,0,sizeof(r->reset)) && memchr(r->measured,0,sizeof(r->measured));
}
void saved_init(void) {
    ESP_ERROR_CHECK(nvs_flash_init());
    ESP_ERROR_CHECK(nvs_open("folio_saved", NVS_READWRITE, &store));
    for (unsigned i=0;i<3;++i) {
        size_t n=sizeof(reading_t);
        reading_t r;
        if (nvs_get_blob(store,keys[i],&r,&n)==ESP_OK && n==sizeof(r) && sane(&r)) records[i]=r;
    }
}
uint32_t saved_epoch(unsigned i) { return i<3 ? records[i].epoch : 0; }

bool saved_matches(unsigned i, const reading_t *r) {
    return i < 3 && memcmp(r, &records[i], sizeof(*r)) == 0;
}

bool saved_put(unsigned i,const reading_t *r) {
    if (i>=3 || !sane(r)) return false;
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
    if (i >= 3) return false;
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
