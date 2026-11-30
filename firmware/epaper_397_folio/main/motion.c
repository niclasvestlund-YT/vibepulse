#include "motion.h"
#include <string.h>
#include "esp_timer.h"

typedef struct {unsigned offset, x_byte, y, stride, height;} patch_t;
#include "motion_table.h"
extern const uint8_t art[] asm("_binary_motion_raw_start");

// Entries refer to poses within a direction's pair of patches. Zero is neutral.
static const uint8_t poses[4][5]={{1,2,0},{1,0},{1,2,1,0},{1,0}};
static const int hold_ms[4]={115,360,170,130};
static unsigned profile, direction, step, pose;
static bool active;
static int64_t deadline;

void motion_start(unsigned page, bool forward) {
    profile=page; direction=forward; step=0; pose=0; active=true;
}
unsigned motion_pose(void) { return pose; }
void motion_schedule(void) {
    deadline=esp_timer_get_time()+1000*(pose ? hold_ms[profile] : 120);
}
bool motion_advance(void) {
    if (!active || esp_timer_get_time()<deadline) return false;
    pose=poses[profile][step++];
    if (!pose) active=false;
    return true;
}
void motion_apply(uint8_t *frame) {
    if (!pose) return;
    const patch_t *p=&motion[2*profile+direction][pose-1];
    for (unsigned row=0;row<p->height;++row)
        memcpy(frame+(p->y+row)*100+p->x_byte,art+p->offset+row*p->stride,p->stride);
}
