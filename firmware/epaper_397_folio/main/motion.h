#pragma once
#include <stdbool.h>
#include <stdint.h>

void motion_start(unsigned page, bool forward);
bool motion_advance(void);
void motion_apply(uint8_t *frame);
void motion_schedule(void);
unsigned motion_pose(void);
