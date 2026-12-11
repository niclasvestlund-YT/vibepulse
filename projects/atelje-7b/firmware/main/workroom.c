#include "bsp/esp-bsp.h"
#include "bsp/display.h"
#include "driver/usb_serial_jtag.h"
#include "esp_heap_caps.h"
#include "esp_psram.h"
#include "esp_jpeg_dec.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lvgl.h"
#include "src/misc/cache/instance/lv_image_cache.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "offsets.h"
#include "usage.h"
#include "nvs_flash.h"
#include "nvs.h"
#include "atelje_atlas.h"
#include "atelje_audio.h"
static uint8_t daylight;
static nvs_handle_t prefs;
static lv_obj_t *heads[3];
enum { PHOTO_GROUPS=sizeof(photo_groups)/sizeof(photo_groups[0]) };
static lv_image_dsc_t photo_frames[CLAUDE_DETAIL_GROUP][MAX_ATELJE_FRAMES];
static unsigned shown_group[3], shown_pose[3];
static unsigned portrait_tick;
static lv_obj_t *detail_portrait;
static lv_image_dsc_t detail_frame;
static uint8_t *detail_pixels;
static size_t detail_capacity;
static unsigned detail_decode_max_ms;
static unsigned detail_group, detail_pose, detail_age, detail_seed, codex_variant;
static int detail_yaw, home_yaw;
static void paint_detail(bool advance);
#include "esp_rom_crc.h"
#include <stdlib.h>

extern const uint8_t art[];
static lv_image_dsc_t shell;
static unsigned taps;
static int usage_page;
static lv_obj_t *backdrop;
static lv_obj_t *portrait_shade;
static lv_image_dsc_t shade_mask;
typedef struct { uint8_t *data; unsigned size; } QuotaPage;
enum { SERVICES_PAGE=10, PAGES_PER_THEME=11, PAGE_COUNT=2*PAGES_PER_THEME };
static QuotaPage quota[PAGE_COUNT], staging[PAGE_COUNT];
static unsigned staged, expected, syncs;
enum { SNAPSHOT_LEASE_MAX_MS=180000 };
static uint32_t snapshot_seen, snapshot_lease;
static bool showing_flash_page;
static lv_obj_t *snapshot_label;
enum { ATTENTION_NONE, ATTENTION_CLAUDE, ATTENTION_CODEX };
static const char *const attention_name[]={"none","claude","codex"};
static unsigned attention_agent, attention_lease;
static size_t knock_count, knock_capacity;
static uint8_t (*knock_ids)[16];
static uint32_t attention_seen;
static lv_obj_t *attention_banner, *attention_rule, *attention_label;

static void show_snapshot_status(void) {
    if(usage_page<=3 && (showing_flash_page || snapshot_lease==0))
        lv_obj_remove_flag(snapshot_label,LV_OBJ_FLAG_HIDDEN);
    else
        lv_obj_add_flag(snapshot_label,LV_OBJ_FLAG_HIDDEN);
}

static void set_snapshot_lease(uint32_t lease) {
    snapshot_seen=lv_tick_get();
    snapshot_lease=lease;
    show_snapshot_status();
}

static void show_attention(void) {
    if(usage_page || attention_agent==ATTENTION_NONE){
        lv_obj_add_flag(attention_banner,LV_OBJ_FLAG_HIDDEN);
        return;
    }
    lv_obj_set_pos(attention_banner,attention_agent==ATTENTION_CODEX?358:16,352);
    lv_obj_set_style_bg_color(attention_banner,lv_color_hex(daylight?0xf6f2eb:0x1a1a1a),0);
    lv_obj_set_style_bg_opa(attention_rule,LV_OPA_COVER,0);
    lv_obj_set_style_bg_color(attention_rule,lv_color_hex(daylight?0x935411:0xf5c788),0);
    lv_label_set_text(attention_label,"Reply needed on Mac");
    lv_obj_set_style_text_color(attention_label,lv_color_hex(daylight?0x232a29:0xf4f2ed),0);
    lv_obj_remove_flag(attention_banner,LV_OBJ_FLAG_HIDDEN);
}

static void set_photo(unsigned agent,unsigned pose) {
    unsigned group=agent==2?2+daylight:agent;
    if(pose==shown_pose[agent] && group==shown_group[agent])return;
    shown_group[agent]=group;
    shown_pose[agent]=pose;
    if(!pose){
        lv_obj_add_flag(heads[agent],LV_OBJ_FLAG_HIDDEN);
    }else{
        lv_image_set_src(heads[agent],&photo_frames[group][pose]);
        lv_obj_remove_flag(heads[agent],LV_OBJ_FLAG_HIDDEN);
    }
}

static void set_attention(unsigned agent,unsigned lease) {
    bool expired=attention_agent && lv_tick_elaps(attention_seen)>=attention_lease;
    if(agent!=ATTENTION_CODEX || agent!=attention_agent || expired)atelje_audio_lease(0);
    if(agent==ATTENTION_CODEX)atelje_audio_lease(lease);
    attention_seen=lv_tick_get();
    attention_lease=lease;
    if(agent==attention_agent && !expired)return;
    attention_agent=agent;
    show_attention();
}

static int hex_nibble(char c) {
    if(c>='0' && c<='9')return c-'0';
    if(c>='a' && c<='f')return c-'a'+10;
    return -1;
}

static const char *request_knock(const char *text) {
    uint8_t id[16];
    if(strlen(text)!=32)return "invalid";
    for(unsigned i=0;i<sizeof(id);i++){
        int hi=hex_nibble(text[i*2]),lo=hex_nibble(text[i*2+1]);
        if(hi<0 || lo<0)return "invalid";
        id[i]=(uint8_t)(hi*16+lo);
    }
    for(size_t i=0;i<knock_count;i++)
        if(!memcmp(knock_ids[i],id,sizeof(id)))return "duplicate";
    uint32_t elapsed=lv_tick_elaps(attention_seen);
    if(attention_agent!=ATTENTION_CODEX || elapsed>=attention_lease)return "inactive";
    if(knock_count==knock_capacity){
        size_t capacity=knock_capacity+64;
        void *ids=heap_caps_realloc(knock_ids,capacity*sizeof(id),MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
        if(!ids)return "unavailable";
        knock_ids=ids;
        knock_capacity=capacity;
    }
    // A different, confirmed request supersedes any still queued for a previous event.
    atelje_audio_lease(0);
    elapsed=lv_tick_elaps(attention_seen);
    if(elapsed>=attention_lease)return "inactive";
    atelje_audio_lease(attention_lease-elapsed);
    if(!atelje_audio_knock())return "unavailable";
    memcpy(knock_ids[knock_count++],id,sizeof(id));
    return "accepted";
}

static lv_image_dsc_t descriptor(int w,int h,const uint8_t *pixels) {
    return (lv_image_dsc_t){.header={.magic=LV_IMAGE_HEADER_MAGIC,.cf=LV_COLOR_FORMAT_RGB565,.w=w,.h=h,.stride=w*2},.data_size=w*h*2,.data=pixels};
}
static lv_image_dsc_t framebuffer(int w,int h) {
    uint8_t *pixels=heap_caps_aligned_alloc(32,w*h*2,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    assert(pixels);
    return descriptor(w,h,pixels);
}
static bool decode_data(const uint8_t *bytes,unsigned length,lv_image_dsc_t *frame) {
    jpeg_dec_config_t cfg=DEFAULT_JPEG_DEC_CONFIG();
    cfg.output_type=JPEG_PIXEL_FORMAT_RGB565_LE;
    jpeg_dec_handle_t dec=NULL;
    if(jpeg_dec_open(&cfg,&dec)!=JPEG_ERR_OK)return false;
    jpeg_dec_io_t io={.inbuf=(uint8_t *)bytes,.inbuf_len=length,.outbuf=(uint8_t *)frame->data};
    jpeg_dec_header_info_t info;
    bool ok=jpeg_dec_parse_header(dec,&io,&info)==JPEG_ERR_OK &&
      info.width==frame->header.w && info.height==frame->header.h && jpeg_dec_process(dec,&io)==JPEG_ERR_OK;
    jpeg_dec_close(dec);return ok;
}

// Group zero is the unmodified portrait on the quota page. All detail poses share
// one RGB565 surface; a change of agent, theme or layout never accumulates frames.
static void set_detail_photo(unsigned group,unsigned pose) {
    if(!pose)group=0;
    if(group==detail_group && pose==detail_pose)return;
    if(pose && detail_pixels){
        unsigned id=photo_groups[group].start+pose;
        lv_image_cache_drop(&detail_frame);
        detail_frame=descriptor(photo_groups[group].w,photo_groups[group].h,detail_pixels);
        uint32_t start=lv_tick_get();
        if(decode_data(art+parts[id][0],parts[id][1],&detail_frame)){
            unsigned elapsed=lv_tick_elaps(start);
            if(elapsed>detail_decode_max_ms)detail_decode_max_ms=elapsed;
            detail_group=group;
            detail_pose=pose;
            lv_obj_set_pos(detail_portrait,photo_groups[group].x,photo_groups[group].y);
            lv_image_set_src(detail_portrait,&detail_frame);
            lv_obj_remove_flag(detail_portrait,LV_OBJ_FLAG_HIDDEN);
            return;
        }
    }
    detail_group=detail_pose=0;
    lv_obj_add_flag(detail_portrait,LV_OBJ_FLAG_HIDDEN);
}

// The optional Ateljé marker follows JFIF APP0. Older photos keep their neutral
// appearance until a page with a known crop arrives in a successful COMMIT.
static unsigned codex_layout(const uint8_t *jpeg,unsigned len) {
    if(!jpeg || len<11 || memcmp(jpeg,"\xff\xd8\xff\xe0",4) || memcmp(jpeg+6,"JFIF\0",5))return 0;
    unsigned offset=4+((unsigned)jpeg[4]<<8)+jpeg[5];
    if(offset<11 || offset+15>len || memcmp(jpeg+offset,"\xff\xfe\x00\x0d" "ATELJE-CX-",14))return 0;
    return jpeg[offset+14]=='1'?1:jpeg[offset+14]=='2'?2:0;
}
static lv_obj_t *image_at(lv_obj_t *parent,int x,int y) {
    lv_obj_t *obj=lv_image_create(parent);
    lv_obj_set_pos(obj,x,y);
    lv_obj_remove_flag(obj,LV_OBJ_FLAG_CLICKABLE);
    return obj;
}

static void create_portrait_shade(lv_obj_t *parent) {
    // A feathered dark exposure over the photograph. Quota text stays still and at full contrast.
    enum { WIDTH=344, HEIGHT=204 };
    uint8_t *pixels=heap_caps_malloc(WIDTH*HEIGHT,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    if(!pixels)return;
    for(int y=0;y<HEIGHT;y++){
        int dy=2*y-(HEIGHT-1);
        int wy=255-(255*dy*dy)/((HEIGHT-1)*(HEIGHT-1));
        for(int x=0;x<WIDTH;x++){
            int dx=2*x-(WIDTH-1);
            int wx=255-(255*dx*dx)/((WIDTH-1)*(WIDTH-1));
            pixels[WIDTH*y+x]=(uint8_t)((wx*wy)/255);
        }
    }
    shade_mask=(lv_image_dsc_t){.header={.magic=LV_IMAGE_HEADER_MAGIC,.cf=LV_COLOR_FORMAT_A8,
        .w=WIDTH,.h=HEIGHT,.stride=WIDTH},.data_size=WIDTH*HEIGHT,.data=pixels};
    portrait_shade=image_at(parent,0,0);
    lv_image_set_src(portrait_shade,&shade_mask);
    lv_obj_set_style_image_recolor(portrait_shade,lv_color_black(),0);
    lv_obj_add_flag(portrait_shade,LV_OBJ_FLAG_HIDDEN);
}

static void shade_opacity(void *object,int32_t opacity) {
    lv_obj_set_style_image_opa(object,(lv_opa_t)opacity,0);
    if(opacity==0)lv_obj_add_flag(object,LV_OBJ_FLAG_HIDDEN);
}

static void reveal_portrait(int page) {
    if(!portrait_shade)return;
    static const lv_point_t center[]={{811,244},{228,252},{214,189}};
    const lv_point_t p=center[page-1];
    lv_obj_set_pos(portrait_shade,p.x-shade_mask.header.w/2,p.y-shade_mask.header.h/2);
    lv_obj_remove_flag(portrait_shade,LV_OBJ_FLAG_HIDDEN);
    lv_anim_t animation;
    lv_anim_init(&animation);
    lv_anim_set_var(&animation,portrait_shade);
    lv_anim_set_exec_cb(&animation,shade_opacity);
    lv_anim_set_values(&animation,78,0);
    lv_anim_set_duration(&animation,240);
    lv_anim_set_path_cb(&animation,lv_anim_path_ease_out);
    lv_anim_start(&animation);
}

static void display_usage(int page) {
    if(portrait_shade){
        lv_anim_delete(portrait_shade,shade_opacity);
        lv_obj_add_flag(portrait_shade,LV_OBJ_FLAG_HIDDEN);
    }
    if(page!=usage_page){
        set_detail_photo(0,0);
        detail_age=0;
        detail_seed=portrait_tick%19;
        detail_yaw=0;
    }
    usage_page=page;
    show_attention();
    for(int i=0;i<3;i++){
        set_photo(i,0);
    }
    lv_image_cache_drop(&shell);
    int live=daylight*PAGES_PER_THEME+page;
    const uint8_t *source=quota[live].data;
    unsigned size=quota[live].size;
    showing_flash_page=!source || !decode_data(source,size,&shell);
    if(showing_flash_page){
        unsigned id=USAGE_START+live;
        source=art+parts[id][0];size=parts[id][1];
        assert(decode_data(source,size,&shell));
    }
    codex_variant=page==2?codex_layout(source,size):0;
    lv_obj_set_pos(snapshot_label,page?360:565,page?48:19);
    lv_obj_set_style_text_color(snapshot_label,lv_color_hex(page && daylight?0x514c48:0xdbd7cf),0);
    show_snapshot_status();
    lv_image_set_src(backdrop,&shell);lv_obj_invalidate(backdrop);
    if(page>=1 && page<=3)paint_detail(false);
}
static void act(int x,int y) {
    if(x<0 || x>=1024 || y<0 || y>=600)return;
    if(y>=6 && ((!usage_page && y<60 && x>=858 && x<1004) ||
                 (usage_page && y<=62 && x>=691 && x<=838))){
        daylight=!daylight;
        if(prefs && nvs_set_u8(prefs,"daylight",daylight)==ESP_OK)nvs_commit(prefs);
        display_usage(usage_page);
    }else if(usage_page && y<=64 && x>=840){
        display_usage(0);
    }else if(!usage_page && y>=60 && y<493){
        int agent_page=1+(x>=341)+(x>=682);
        display_usage(agent_page);
        reveal_portrait(agent_page);
    }else if(!usage_page && y>=496){
        display_usage(4+(6*x)/1024);
    }
}
static void tap(lv_event_t *e) {
    lv_point_t p;
    lv_indev_get_point(lv_event_get_indev(e),&p);
    taps++;
    act(p.x,p.y);
}

// Smoothstep, rounded to a photographic pose. Gesture timing is in 85 ms ticks.
static unsigned eased_pose(unsigned t,unsigned duration,unsigned peak) {
    unsigned cube=duration*duration*duration;
    return (peak*t*t*(3*duration-2*t)+cube/2)/cube;
}

static unsigned gesture(unsigned phase,unsigned start,unsigned rise,unsigned hold,unsigned fall,unsigned peak) {
    if(phase<=start)return 0;
    unsigned t=phase-start;
    if(t<rise)return eased_pose(t,rise,peak);
    t-=rise;
    if(t<=hold)return peak;
    t-=hold;
    return t<fall?eased_pose(fall-t,fall,peak):0;
}

static unsigned crab_blink(unsigned tick) {
    unsigned phase=tick%CRAB_BLINK_PERIOD;
    for(unsigned i=0;i<sizeof(crab_blink_starts)/sizeof(crab_blink_starts[0]);i++){
        unsigned start=crab_blink_starts[i];
        if(phase<=start)break;
        if(phase-start<4)return gesture(phase,start,2,0,2,CRAB_BLINK_STEPS);
    }
    return 0;
}

static int approach_yaw(int current,int target) {
    return current+(target>current)-(target<current);
}

static unsigned orb_blink(unsigned tick) {
    unsigned pose=gesture(tick%89,10,2,0,3,BLINK_STEPS);
    return pose?pose:gesture(tick%257,155,2,0,2,BLINK_STEPS);
}

static void paint_detail(bool advance) {
    unsigned age=detail_age,t=age+detail_seed;
    unsigned group=0,pose=0;
    if(usage_page==1){
        unsigned blink=crab_blink(t);
        if(blink){
            group=CLAUDE_DETAIL_GROUP;
            pose=blink;
        }else{
            group=CLAUDE_BODY_GROUP+daylight;
            unsigned rise=age<=11?gesture(age,0,4,2,5,3):0;
            if(t>=97)rise=gesture(t%97,3,8,3,9,3);
            unsigned lean=gesture(t%97,47,7,2,10,3);
            pose=lean?DETAIL_TURN_STEPS+lean:rise;
        }
    }else if(usage_page==2 && codex_variant){
        group=(codex_variant==2?CODEX_EXTENDED_GROUP:CODEX_BODY_GROUP)+daylight;
        unsigned right=age<=11?gesture(age,0,4,2,5,DETAIL_TURN_STEPS):gesture(t%137,94,7,2,11,3);
        unsigned left=gesture(t%137,44,9,3,10,3);
        pose=left?DETAIL_TURN_STEPS+left:right;
    }else if(usage_page==3){
        group=GROK_BODY_GROUP+daylight;
        unsigned outward=age<=13?gesture(age,0,5,3,5,DETAIL_TURN_STEPS):gesture(t%157,51,9,5,10,4);
        if(age>13 && !outward)outward=gesture(t%157,119,7,3,9,3);
        bool pending=attention_agent==ATTENTION_CODEX;
        if(advance)detail_yaw=approach_yaw(detail_yaw,pending?-(int)DETAIL_TURN_STEPS:(int)outward);
        if(detail_yaw<0)pose=DETAIL_TURN_STEPS-detail_yaw;
        else if(detail_yaw>0)pose=detail_yaw;
        else if(!pending){
            unsigned blink=orb_blink(t);
            if(blink)pose=2*DETAIL_TURN_STEPS+blink;
        }
    }
    set_detail_photo(group,pose);
}

static unsigned resting_pose(unsigned agent,unsigned tick) {
    if(agent==0){
        // The clay crab shifts onto one foot, pauses, then settles onto the other.
        unsigned phase=tick%97;
        unsigned blink=crab_blink(tick);
        if(blink)return 2*LEAN_STEPS+blink;
        unsigned right=gesture(phase,3,8,3,9,LEAN_STEPS);
        unsigned left=gesture(phase,47,7,2,10,LEAN_STEPS-1);
        return left?LEAN_STEPS+left:right;
    }
    if(agent==1){
        unsigned phase=tick%137;
        unsigned left=gesture(phase,16,15,3,16,LEAN_STEPS-1);
        unsigned right=gesture(phase,91,9,2,14,LEAN_STEPS-2);
        return left?LEAN_STEPS+left:right;
    }
    unsigned outward=gesture(tick%181,41,17,11,19,OUTWARD_STEPS);
    if(!outward)outward=gesture(tick%223,134,11,5,14,3);
    bool pending=attention_agent==ATTENTION_CODEX;
    home_yaw=approach_yaw(home_yaw,pending?-(int)TURN_STEPS:(int)outward);
    if(home_yaw<0)return -home_yaw;
    if(home_yaw>0)return TURN_STEPS+BLINK_STEPS+home_yaw;
    unsigned blink=pending?0:orb_blink(tick);
    return blink?TURN_STEPS+blink:0;
}

static void animate(lv_timer_t *t) {
    (void)t;
    if(snapshot_lease && lv_tick_elaps(snapshot_seen)>=snapshot_lease)
        set_snapshot_lease(0);
    if(attention_agent && lv_tick_elaps(attention_seen)>=attention_lease)
        set_attention(ATTENTION_NONE,0);
    if(usage_page>=1 && usage_page<=3){
        detail_age++;
        paint_detail(true);
        return;
    }
    if(usage_page!=0)return;
    portrait_tick++;
    set_photo(0,resting_pose(0,portrait_tick));
    set_photo(1,resting_pose(1,portrait_tick));
    set_photo(2,resting_pose(2,portrait_tick));
}

static void receive_page(unsigned page,unsigned length,uint32_t crc,bool pull) {
    char reply[96];
    unsigned bit=page<PAGE_COUNT ? 1U<<page : 0;
    if(!bit || !(expected&bit) || !length || length>220000){
        int n=snprintf(reply,sizeof(reply),"REJECT %u unexpected-page-or-length\n",page);
        usb_serial_jtag_write_bytes(reply,n,pdMS_TO_TICKS(150));
        return;
    }
    // A replacement must pass its own CRC before this page can be committed.
    staged&=~bit;
    free(staging[page].data);
    staging[page]=(QuotaPage){0};
    uint8_t *bytes=heap_caps_malloc(length,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    if(!bytes){
        int n=snprintf(reply,sizeof(reply),"REJECT %u no-memory %u\n",page,length);
        usb_serial_jtag_write_bytes(reply,n,pdMS_TO_TICKS(150));
        return;
    }
    unsigned done=0;
    while(done<length){
        unsigned block=length-done;
        if(pull && block>2048)block=2048;
        int n=pull ? snprintf(reply,sizeof(reply),"SEND %u %u %u\n",page,done,block)
                   : snprintf(reply,sizeof(reply),"SEND\n");
        usb_serial_jtag_write_bytes(reply,n,pdMS_TO_TICKS(150));
        unsigned end=done+block;
        while(done<end){
            int got=usb_serial_jtag_read_bytes(bytes+done,end-done,pdMS_TO_TICKS(1800));
            if(got<=0)break;
            done+=got;
        }
        if(done<end)break;
    }
    uint32_t actual=esp_rom_crc32_le(0,bytes,done);
    int n;
    if(done==length && actual==crc){
        staging[page]=(QuotaPage){bytes,done};
        staged|=bit;
        n=snprintf(reply,sizeof(reply),"SAVED %u\n",page);
    }else{
        free(bytes);
        n=snprintf(reply,sizeof(reply),"RETRY %u %s bytes=%u/%u crc=%08lx/%08lx\n",
              page,done==length?"crc":"short",done,length,(unsigned long)actual,(unsigned long)crc);
    }
    usb_serial_jtag_write_bytes(reply,n,pdMS_TO_TICKS(150));
}

void app_main(void) {
    if(nvs_flash_init()==ESP_OK && nvs_open("folio_ui",NVS_READWRITE,&prefs)==ESP_OK){
        nvs_get_u8(prefs,"daylight",&daylight);daylight=!!daylight;
    }
    usb_serial_jtag_driver_config_t usb={.rx_buffer_size=8192,.tx_buffer_size=1024};
    ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&usb));
    bsp_display_cfg_t cfg={.lv_adapter_cfg=ESP_LV_ADAPTER_DEFAULT_CONFIG(),.rotation=ESP_LV_ADAPTER_ROTATE_180,.tear_avoid_mode=ESP_LV_ADAPTER_TEAR_AVOID_MODE_TRIPLE_PARTIAL,.touch_flags={.swap_xy=0,.mirror_x=0,.mirror_y=0}};
    assert(bsp_display_start_with_config(&cfg) && bsp_display_get_input_dev());
    bsp_display_lock(-1);
    lv_obj_t *screen=lv_screen_active();
    lv_obj_remove_flag(screen,LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_event_cb(screen,tap,LV_EVENT_CLICKED,NULL);
    shell=framebuffer(1024,600);
    backdrop=image_at(screen,0,0);
    for(unsigned group=0;group<CLAUDE_DETAIL_GROUP;group++){
        for(int j=1;j<photo_groups[group].count;j++){
            unsigned id=photo_groups[group].start+j;
            lv_image_dsc_t frame=framebuffer(photo_groups[group].w,photo_groups[group].h);
            assert(decode_data(art+parts[id][0],parts[id][1],&frame));
            photo_frames[group][j]=frame;
        }
    }
    for(unsigned i=0;i<3;i++){
        heads[i]=image_at(screen,photo_groups[i].x,photo_groups[i].y);
        lv_obj_add_flag(heads[i],LV_OBJ_FLAG_HIDDEN);
    }
    for(unsigned group=CLAUDE_DETAIL_GROUP;group<PHOTO_GROUPS;group++){
        size_t bytes=(size_t)photo_groups[group].w*photo_groups[group].h*2;
        if(bytes>detail_capacity)detail_capacity=bytes;
    }
    detail_pixels=heap_caps_aligned_alloc(32,detail_capacity,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    detail_portrait=image_at(screen,0,0);
    lv_obj_add_flag(detail_portrait,LV_OBJ_FLAG_HIDDEN);
    create_portrait_shade(screen);
    attention_banner=lv_obj_create(screen);
    lv_obj_remove_style_all(attention_banner);
    lv_obj_set_size(attention_banner,308,21);
    lv_obj_set_style_bg_opa(attention_banner,LV_OPA_COVER,0);
    lv_obj_remove_flag(attention_banner,LV_OBJ_FLAG_CLICKABLE|LV_OBJ_FLAG_SCROLLABLE);
    attention_rule=lv_obj_create(attention_banner);
    lv_obj_remove_style_all(attention_rule);
    lv_obj_set_pos(attention_rule,7,3);
    lv_obj_set_size(attention_rule,3,15);
    lv_obj_set_style_bg_opa(attention_rule,LV_OPA_COVER,0);
    lv_obj_remove_flag(attention_rule,LV_OBJ_FLAG_CLICKABLE|LV_OBJ_FLAG_SCROLLABLE);
    attention_label=lv_label_create(attention_banner);
    lv_obj_set_pos(attention_label,17,1);
    lv_obj_set_style_text_font(attention_label,&lv_font_montserrat_16,0);
    lv_obj_remove_flag(attention_label,LV_OBJ_FLAG_CLICKABLE);
    snapshot_label=lv_label_create(screen);
    lv_label_set_text_static(snapshot_label,"Saved reading");
    lv_obj_set_style_text_font(snapshot_label,&lv_font_montserrat_14,0);
    lv_obj_remove_flag(snapshot_label,LV_OBJ_FLAG_CLICKABLE);
    display_usage(0);
    lv_timer_create(animate,85,NULL);
    bsp_display_unlock();
    bsp_display_backlight_on();
    atelje_audio_init();
    char line[80];size_t n=0;
    for(;;){
        char c;
        if(usb_serial_jtag_read_bytes(&c,1,pdMS_TO_TICKS(200))!=1)continue;
        if(c!='\n'){if(n+1<sizeof(line))line[n++]=c;continue;}
        line[n]=0;n=0;
        unsigned page,len_bytes,crc;
        unsigned mask;
        if(sscanf(line,"SYNC22 %x",&mask)==1 && mask && mask<(1U<<PAGE_COUNT)){
            for(int i=0;i<PAGE_COUNT;i++){free(staging[i].data);staging[i]=(QuotaPage){0};}
            expected=mask;staged=0;
            usb_serial_jtag_write_bytes("READY\n",6,pdMS_TO_TICKS(150));
            continue;
        }
        bool pull=strncmp(line,"PULL22 ",7)==0;
        if(sscanf(line,pull?"PULL22 %u %u %x":"PAGE22 %u %u %x",&page,&len_bytes,&crc)==3){
            receive_page(page,len_bytes,crc,pull);
            continue;
        }
        bsp_display_lock(-1);
        if(strcmp(line,"MOTIONMEM")==0){
            char reply[160];
            int len=snprintf(reply,sizeof(reply),"MOTIONMEM psram=%u free=%u detail_bytes=%u max_decode_ms=%u codex_variant=%u\n",
                (unsigned)esp_psram_get_size(),(unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM),
                detail_pixels?(unsigned)detail_capacity:0,detail_decode_max_ms,codex_variant);
            bsp_display_unlock();
            usb_serial_jtag_write_bytes(reply,len,pdMS_TO_TICKS(150));
            continue;
        }
        int x,y;
        const char *knock_status="idle";
        if(sscanf(line,"T %d %d",&x,&y)==2)act(x,y);
        if(strncmp(line,"SNAPSHOT ",9)==0){
            unsigned lease;char extra;
            bool valid=syncs && sscanf(line+9,"%u %c",&lease,&extra)==1 && lease<=SNAPSHOT_LEASE_MAX_MS;
            set_snapshot_lease(valid?lease:0);
        }
        if(strncmp(line,"ATTENTION ",10)==0){
            char provider[8],extra;
            unsigned lease=0,agent=ATTENTION_NONE;
            if(sscanf(line+10,"%7s %u %c",provider,&lease,&extra)==2 && lease>0 && lease<=12000){
                if(strcmp(provider,"codex")==0)agent=ATTENTION_CODEX;
                else if(strcmp(provider,"claude")==0)agent=ATTENTION_CLAUDE;
            }
            set_attention(agent,lease);
        }
        if(strncmp(line,"KNOCK ",6)==0)knock_status=request_knock(line+6);
        if(strcmp(line,"COMMIT22")==0 && expected && staged==expected){
            bool redraw=usage_page>=0 && usage_page<PAGES_PER_THEME && (staged & (1U<<(usage_page+daylight*PAGES_PER_THEME)));
            for(int i=0;i<PAGE_COUNT;i++)if(staged&(1U<<i)){free(quota[i].data);quota[i]=staging[i];staging[i]=(QuotaPage){0};}
            syncs++;staged=0;expected=0;if(redraw)display_usage(usage_page);
        }
        char out[384];
        int len=snprintf(out,sizeof(out),"WORKROOM touch=%s taps=%u ATTN1 attention=%s SNAP1 snapshot=%s ATELJE1 KNOCK1 knock=%s knocks=%u audio_writes=%u audio_errors=%u USAGE_ONLY SERV22 PULL22 USAGE7B page=%d syncs=%u poses=%u heads=%u,%u,%u detail_eye=%u profile=%u,%u theme=%s\n",
            bsp_display_get_input_dev()?"ready":"missing",taps,attention_name[attention_agent],
            snapshot_lease?"fresh":"saved",knock_status,(unsigned)knock_count,
            (unsigned)atelje_audio_writes(),(unsigned)atelje_audio_errors(),usage_page,syncs,portrait_tick,
            shown_pose[0],shown_pose[1],shown_pose[2],detail_group==CLAUDE_DETAIL_GROUP?detail_pose:0,
            detail_group,detail_pose,daylight?"light":"dark");
        bsp_display_unlock();
        usb_serial_jtag_write_bytes(out,len,pdMS_TO_TICKS(150));
    }
}
