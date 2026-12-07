#pragma once
#include "esp_err.h"
esp_err_t panel_power_init(void);
void panel_power_on(void);
void panel_power_off(void);
esp_err_t panel_battery_present(int *present);
