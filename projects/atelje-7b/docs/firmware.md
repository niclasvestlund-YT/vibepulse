# Firmware

`firmware/workroom.c` is an LVGL application for the Waveshare ESP32-P4-WIFI6-Touch-LCD-7B. It does not
include Waveshare source. It is compiled with the compile flags of, and linked against, a finished build of
Waveshare's own example. `firmware/atelje_audio.h` is a synthesized "knock" sound played through the board's
ES8311 codec when Codex is waiting for you.

The author built it on macOS with ESP-IDF 5.5. This procedure is **unverified on other setups**.

## What the firmware does

* Holds 22 JPEG pages (11 per theme) in PSRAM, decoded on demand, and handles touch navigation, the theme switch and the Home button.
* Serial protocol over USB serial/JTAG, newline separated. The reply to `?` is a `WORKROOM ...` line that advertises capabilities:
  `USAGE7B`, `ATELJE1`, `SERV22`, `PULL22`, `ATTN1`, `KNOCK1`, `SNAP1`.
* `SYNC22`, `PAGE22` / `PULL22` and `COMMIT22` upload a new page set. `ATTENTION <provider> <lease_ms>` shows a banner for a lease. `KNOCK` plays the knock. `SNAPSHOT <lease_ms>` (at most 180 s) shows a "Saved reading" label while the bridge is displaying a saved rather than a live reading.

## Build steps

1. Get Waveshare's example (Apache-2.0):

   ```sh
   git clone https://github.com/waveshareteam/ESP32-P4-WIFI6-Touch-LCD-7B.git
   cd ESP32-P4-WIFI6-Touch-LCD-7B/examples/esp-idf/08_lvgl_display_panel
   idf.py set-target esp32p4 && idf.py build
   ```

   Follow Waveshare's README for ESP-IDF 5.5 installation and component fetching.
2. Generate the art blob and headers from your own art (`art/README.md`), from `projects/atelje-7b`:

   ```sh
   ATELJE_ART_DIR=/path/to/your/art python host/pack_usage.py
   ```

   This writes `firmware/art.bin`, `offsets.h`, `usage.h` and `atelje_atlas.h` (all git-ignored).
3. Relink with the example's toolchain:

   ```sh
   export ATELJE_REFERENCE_BUILD=/path/to/08_lvgl_display_panel/build
   export ATELJE_REFERENCE_SOURCE=main.c      # the example source whose compile command is reused
   python firmware/build.py                   # needs ninja and esptool on PATH / in the venv
   ```

   Output: `firmware/workroom.bin`.
4. Flash `workroom.bin` to the app partition of your board with `esptool` or `idf.py flash`, using the offset of
   the example's app partition. Back up the board's flash first (`esptool read_flash`) so you can restore it.

No firmware binary is distributed with this repository.
