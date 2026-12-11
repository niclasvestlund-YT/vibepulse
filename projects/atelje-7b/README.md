# Ateljé: an AI-usage panel for the Waveshare ESP32-P4 7" touch display

Ateljé shows how much of your Claude Code, Codex and Grok subscription quota is left, plus
spend on a few API and hosting services, on a 1024x600 touch display that sits on your desk.
A small Python bridge on your computer reads the numbers, renders the pages as JPEGs and
pushes them to the board over USB. The board keeps the pages in PSRAM and handles touch,
theme switching, little idle animations of the three figures and an attention banner on its own.

![Ateljé rendered with demo data](docs/preview-demo.png)

The picture is rendered from made-up demo data (`fixtures/`). **Nothing in it comes from a real account**,
and the service logos are neutral placeholders.

### Two art sets, two licences

| Set | Folder | Licence | Select |
|---|---|---|---|
| The original art from the reel: the clay crab, the glass cloud and the white ball on the stage | `art-niclas/` | **Not MIT.** Stage scene and photo: © Niclas Vestlund, personal non-commercial use. The characters are based on the Claude Code, Codex and Grok mascots and brands, which belong to Anthropic, OpenAI and xAI respectively; included for personal, non-commercial use only; not affiliated with or endorsed by them | default |
| Open art: Loaf, Pebble and Moss, drawn by `host/make_open_art.py` | `art-open/` | MIT | `ATELJE_ART=open` |

For a fully free, MIT-licensed build, set `ATELJE_ART=open` (or `--art open` for `firmware/build.py`) before every step below.
Your own art: `ATELJE_ART_DIR=/path` (see [art/README.md](art/README.md)). Details in [NOTICE.md](NOTICE.md).

## What was verified, and where

| Step | Status |
|---|---|
| Host setup, tests, demo render, art packing with both art sets | Verified on Linux (Debian, x86_64, Python 3.13) |
| Firmware build with ESP-IDF **v5.5.5** (`firmware/build.py`) | Verified on Linux. Output: `workroom.bin`, about 3.6 MB |
| Flashing a board, running the firmware, touch | **Not verified** for this cleaned version (no board attached to the build machine) |
| Bridge talking to a real board, macOS or Linux | **Not verified** for this cleaned version. The protocol code is unchanged from the author's working Mac setup |
| Firmware build or host setup on macOS / Windows | Not verified. Windows is not supported by the bridge (`fcntl`) |
| `Makefile` targets | Not run (the build machine has no `make`); each target wraps a command above that was verified |
| Clean checkout | Verified: fresh clone of this branch, the steps below, firmware built with no manual edits |

## 1. Hardware

* [Waveshare ESP32-P4-WIFI6-Touch-LCD-7B](https://github.com/waveshareteam/ESP32-P4-WIFI6-Touch-LCD-7B):
  7", 1024x600, GT911 touch, 32 MB flash, PSRAM, ESP32-P4 **Rev 3.x** silicon (the firmware is built for Rev 3.0 and later).
* A USB-C **data** cable to the computer that runs the bridge. The firmware talks over the ESP32-P4's built-in
  USB serial/JTAG, so use the board's USB port that enumerates as "USB JTAG/serial debug unit".
* A computer with macOS or Linux for the bridge. Any of macOS, Linux or Windows/WSL can build firmware.

## 2. Host setup (renderer, bridge, art tools)

From a clean checkout, in `projects/atelje-7b`:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt     # Python 3.11+; or: make venv
```

### Demo mode, no board needed

```sh
.venv/bin/python host/render_demo.py demo-pages         # 22 PNGs, 11 pages x dark/light; or: make demo
```

`ATELJE_DEMO=1` makes every part (bridge included) use the made-up fixtures instead of live data.

### Tests

```sh
cd host && ATELJE_TZ=Europe/Stockholm ../.venv/bin/python -m unittest discover -s . -p 'test_*.py'   # or: make test
```

Tests that compare packed firmware frames run after `host/pack_usage.py` (step 4). One layout test is
tuned to the macOS Avenir Next font and skips elsewhere. `hardware_smoke.py` and `hardware_usage.py` need a
connected board and are run by hand.

## 3. Install ESP-IDF v5.5.5

Waveshare's examples are built in their CI with ESP-IDF v5.5.5, and this firmware was verified with it.
Full guide: <https://docs.espressif.com/projects/esp-idf/en/v5.5.5/esp32p4/get-started/>.

Linux (Debian/Ubuntu) prerequisites:

```sh
sudo apt-get install git wget flex bison gperf python3 python3-pip python3-venv cmake ninja-build ccache \
  libffi-dev libssl-dev dfu-util libusb-1.0-0
```

macOS: `brew install cmake ninja dfu-util` (and Xcode command line tools).

```sh
mkdir -p ~/esp && cd ~/esp
git clone -b v5.5.5 --recursive https://github.com/espressif/esp-idf.git esp-idf-v5.5.5
cd esp-idf-v5.5.5 && ./install.sh esp32p4
. ./export.sh            # in every new shell where you build or flash
```

Avoid `--shallow-submodules` on the clone: it can check out the wrong submodule commits, and the build then
fails with "Include directory ... unity/src is not a directory".

## 4. Build the firmware

In a shell where `. ~/esp/esp-idf-v5.5.5/export.sh` has been run, from `projects/atelje-7b`:

```sh
.venv/bin/python firmware/build.py          # or: make firmware
```

This does three things:

1. `host/pack_usage.py` renders the first-boot pages and cuts the idle-animation frames out of the art set
   into `firmware/main/generated/` (`art.bin` about 2.6 MB, plus `offsets.h`, `usage.h`, `atelje_atlas.h`).
2. `idf.py set-target esp32p4` (first time only). The component manager downloads the Waveshare BSP 3.0.1,
   LVGL 9.5.0 and esp_new_jpeg 1.0.2, as locked in `firmware/dependencies.lock`.
3. `idf.py build`. Result: `firmware/build/workroom.bin`. `art.bin` is linked into it.

Other art: `--art open` for the MIT set, or `--art-dir /path/to/your-art` (see [art/README.md](art/README.md)).
More detail in [docs/firmware.md](docs/firmware.md).

## 5. Flash (not verified on hardware for this version)

Find the port: Linux `ls /dev/ttyACM*` (add yourself to the `dialout` group if you get "permission denied"),
macOS `ls /dev/cu.usbmodem*`. Back up the board first if you want to restore Waveshare's demo later:

```sh
cd firmware
python -m esptool --chip esp32p4 -p PORT read_flash 0 0x2000000 backup-32MiB.bin
```

Then flash bootloader, partition table and app, either with idf.py:

```sh
idf.py -p PORT flash          # from firmware/; or from projects/atelje-7b: make flash PORT=PORT
```

or with esptool directly (the command `idf.py build` prints, from `firmware/`):

```sh
python -m esptool --chip esp32p4 -p PORT -b 460800 --before default_reset --after hard_reset write_flash \
  --flash_mode dio --flash_size 32MB --flash_freq 80m \
  0x2000 build/bootloader/bootloader.bin 0x8000 build/partition_table/partition-table.bin 0x10000 build/workroom.bin
```

If the board does not enter download mode automatically, hold BOOT, tap RESET, release BOOT and run the command again.
After flashing, the panel starts on the first-boot demo pages until the bridge syncs real ones.

## 6. Run the bridge (macOS or Linux)

```sh
export ATELJE_SERIAL_PORT=/dev/ttyACM0        # macOS: /dev/cu.usbmodemXXXX
export ATELJE_TZ=Europe/Stockholm             # your time zone for the timestamps
.venv/bin/python host/bridge.py               # add ATELJE_DEMO=1 to try it without any accounts
```

Claude Code and Codex quotas come from the VibePulse tokenserver, which runs on the same computer. From the
repository root: `python3 tools/tokenserver/tokenserver.py` (serves `127.0.0.1:8737`).
`host/restart_bridge.py` restarts a running bridge so that newly exported variables are picked up.

### Environment variables (names only; keep values out of git and shell history)

| Variable | Purpose |
|---|---|
| `ATELJE_SERIAL_PORT` | Serial port of the board (required for the bridge) |
| `ATELJE_STATE_DIR` | Runtime state: lock, saved readings, SQLite, preview pages (default `./state`) |
| `ATELJE_ART` | Bundled art set: `niclas` (default, not MIT) or `open` (MIT) |
| `ATELJE_ART_DIR` | Any art folder; overrides `ATELJE_ART` |
| `ATELJE_FONT_DIR` | Extra font directory, searched first |
| `ATELJE_TZ` | Time zone for timestamps (default `UTC`) |
| `ATELJE_DEMO=1` | Use the fixtures instead of live data |
| `VIBEPULSE_REPO` | VibePulse checkout used for the optional Grok helper (default: this repository) |
| `ELEVENLABS_API_KEY` | ElevenLabs subscription usage (key needs *User: Read*) |
| `OPENROUTER_MANAGEMENT_KEY` | OpenRouter credits (or `OPENPULSE_PORT` for a local OpenPulse instead) |
| `ANTHROPIC_ADMIN_API_KEY` | Claude Console organization cost report |
| `OPENAI_ADMIN_KEY` | OpenAI organization cost report |
| `PANEL_GITHUB_TOKEN`, `PANEL_GITHUB_USER` or `PANEL_GITHUB_ORG` | GitHub Actions minutes |
| `PANEL_VERCEL_TOKEN`, `PANEL_VERCEL_TEAM_ID`, `PANEL_VERCEL_TRANSFER_SKU` | Vercel data transfer |

Details and limits: [docs/data-sources.md](docs/data-sources.md).

The bridge asks the board what it supports (`?`), uploads 22 JPEG pages with `SYNC22`, `PAGE22`/`PULL22` and
`COMMIT22`, re-renders about once a minute, and polls the tokenserver for a waiting Codex approval
(`ATTENTION`, `KNOCK`). `SNAPSHOT` marks a saved rather than live reading on the panel.

## Layout

| Path | What it is |
|---|---|
| `host/` | Renderer, USB bridge, billing readers, art pipeline (`make_open_art.py`, `atelje_atlas.py`, `pack_usage.py` and the per-figure motion modules), tests |
| `firmware/` | ESP-IDF project: `main/workroom.c` (LVGL app), `main/atelje_audio.h` (synthesized knock), `build.py`, pinned components |
| `art-niclas/` | Default art set (not MIT, see its `LICENSE`): stage and light stage; the motion code carries its outlines |
| `art-open/` | Open art set (MIT): stage, light stage, `profile.json` with the figure outlines |
| `art/` | Put your own art set here or anywhere else (git-ignored) |
| `fixtures/` | Made-up demo data |
| `docs/` | Firmware notes, data sources, demo screenshots |

No firmware binary is committed. A GitHub release could carry `workroom.bin` for people who only want to flash.

## Licence

The code, the fixtures and `art-open/` are MIT, see [LICENSE](LICENSE). **`art-niclas/` is not MIT**: see
[art-niclas/LICENSE](art-niclas/LICENSE). Third-party notes are in [NOTICE.md](NOTICE.md).
