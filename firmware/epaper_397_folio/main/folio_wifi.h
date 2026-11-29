#pragma once
#include "saved.h"

typedef struct { char ssid[33], password[65], host[16]; } wifi_pair_t;
typedef struct { char magic[4]; reading_t readings[3]; uint32_t crc; } wifi_snapshot_t;
_Static_assert(sizeof(wifi_snapshot_t) == 248, "Folio snapshot layout");
bool folio_pair(const wifi_pair_t *pair);
void folio_wifi_start(void);
void folio_wifi_now(void);
bool folio_wifi_receive(wifi_snapshot_t *out);
