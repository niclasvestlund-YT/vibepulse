#pragma once
#include <stdbool.h>
#include <stdint.h>

// Wire format is little endian. Host formats dates in the user's display timezone.
typedef struct {
    uint32_t epoch;
    uint8_t percent;
    char window[24];
    char measured[24];
    char reset[24];
    uint8_t reset_delta[3];
} reading_t;
_Static_assert(sizeof(reading_t)==80,"wire layout");
enum { FABLE_RECORD = 3, READING_COUNT = 4 };
void saved_claude(uint8_t *frame, uint64_t now);
void saved_init(void);
bool saved_put(unsigned page, const reading_t *value);
void saved_draw(unsigned page, uint8_t *frame);
uint32_t saved_epoch(unsigned page);
bool saved_matches(unsigned page, const reading_t *value);
bool saved_expired(unsigned page, uint64_t now);
bool saved_clear(unsigned page);
void saved_status(uint8_t *frame, const char *status);
