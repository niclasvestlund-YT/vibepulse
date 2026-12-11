# Firmware

`firmware/` is a standard ESP-IDF project for the Waveshare ESP32-P4-WIFI6-Touch-LCD-7B. The board support comes from
Waveshare's BSP component on the Espressif component registry; no Waveshare source is copied into this repository.

## Versions (verified build, Linux)

| Part | Version |
|---|---|
| ESP-IDF | v5.5.5 |
| Target | esp32p4, Rev 3.0 minimum (`CONFIG_ESP32P4_REV_MIN_300`) |
| `waveshare/esp32_p4_wifi6_touch_lcd_7b` | 3.0.1 |
| `lvgl/lvgl` | 9.5.0 |
| `espressif/esp_new_jpeg` | 1.0.2 |
| everything else | see `firmware/dependencies.lock` |

The BSP and LVGL pins and most of `sdkconfig.defaults` follow Waveshare's `examples/esp-idf/08_lvgl_display_panel`
at commit `452e998af0fdf200f9ce154efb1f5509854b8b6b` of
<https://github.com/waveshareteam/ESP32-P4-WIFI6-Touch-LCD-7B> (Apache-2.0). You do not need to clone that repository.

## Build

```sh
. ~/esp/esp-idf-v5.5.5/export.sh
cd projects/atelje-7b
.venv/bin/python firmware/build.py [--art niclas|open] [--art-dir DIR] [--flash PORT] [--skip-art]
```

Or by hand:

```sh
.venv/bin/python host/pack_usage.py        # writes firmware/main/generated/
cd firmware && idf.py set-target esp32p4 && idf.py build
```

`main/CMakeLists.txt` stops with a clear message if `main/generated/art.bin` is missing.
Outputs: `firmware/build/workroom.bin` (the app, which includes `art.bin`), `build/bootloader/bootloader.bin`,
`build/partition_table/partition-table.bin`. Partitions: NVS, PHY, and a 12 MB factory app at `0x10000`
(room for bigger art sets than the open one).

## Flash

Not verified on hardware for this version. See README step 5 for the exact `idf.py` and `esptool` commands.

## What the firmware does

* Holds 22 JPEG pages (11 per theme) in PSRAM, decoded on demand, and handles touch navigation, the theme switch
  (saved in NVS) and the Home button.
* Plays idle motion of the three figures from pre-cut JPEG frames (`atelje_atlas.h` describes the groups).
* Serial protocol over USB serial/JTAG, newline separated. The reply to `?` is a `WORKROOM ...` line that advertises
  `USAGE7B`, `ATELJE1`, `SERV22`, `PULL22`, `ATTN1`, `KNOCK1`, `SNAP1`.
* `SYNC22`, `PAGE22` / `PULL22` and `COMMIT22` upload a new page set. `ATTENTION <provider> <lease_ms>` shows a banner
  for a lease. `KNOCK` plays the knock through the ES8311 codec. `SNAPSHOT <lease_ms>` (at most 180 s) shows a
  "Saved reading" label while the bridge displays a saved rather than a live reading.
