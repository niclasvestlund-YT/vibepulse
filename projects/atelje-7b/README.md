# Ateljé: an AI-usage panel for the Waveshare ESP32-P4 7" touch display

Ateljé shows how much of your Claude Code, Codex and Grok subscription quota is left, plus
spend on a few API and hosting services, on a 1024x600 touch display that sits on your desk.
A small Python bridge on your computer reads the numbers, renders the pages as JPEGs and
pushes them to the board over USB serial. The board keeps the pages in PSRAM and handles
touch, theme switching and attention banners on its own.

![Ateljé rendered with demo data](docs/preview-demo.png)

The picture above is rendered from the made-up fixtures in `fixtures/` with neutral placeholder
art. **Nothing in it comes from a real account.** The original build uses a custom studio photograph
and brand artwork that are not part of this repository (see [NOTICE.md](NOTICE.md) and
[art/README.md](art/README.md)).

> **Status: published as-is, from a personal project.** The host side (renderer, bridge, billing
> readers, tests) runs and is tested without hardware. The firmware build and the photo-motion art
> pipeline are included for reference, but they depend on artwork that is not shipped and have only
> been built on the author's machine. Expect to adapt them.

## Hardware

* [Waveshare ESP32-P4-WIFI6-Touch-LCD-7B](https://github.com/waveshareteam/ESP32-P4-WIFI6-Touch-LCD-7B)
  (7", 1024x600, GT911 touch, 32 MB flash, PSRAM).
* A USB cable to the computer running the bridge. macOS or Linux (the bridge uses `fcntl`).
* ESP-IDF 5.5 for the firmware. Not needed to try the renderer.

## Try it without any hardware

```sh
cd projects/atelje-7b
python3 -m venv .venv && . .venv/bin/activate
python -m pip install pillow numpy opencv-python-headless pyserial
python host/render_demo.py demo-pages     # 22 PNGs: 11 pages, dark and light
```

Run the tests (they need no board, no network and no private art):

```sh
cd host
ATELJE_TZ=Europe/Stockholm python -m unittest discover -s . -p 'test_*.py'
```

A few tests skip themselves when the generated firmware art or the macOS Avenir Next font is missing.
`hardware_smoke.py` and `hardware_usage.py` need a connected board and are run by hand.

## Layout

| Path | What it is |
|---|---|
| `host/` | Renderer (`usage.py`, `atelje_surface.py`, `atelje_detail.py`, `atelje_service_detail.py`), USB bridge (`bridge.py`, `restart_bridge.py`), billing readers (`billing_sources.py`, `hosting_sources.py`, `service_panel.py`), tests |
| `host/atelje_atlas.py`, `atelje_claude.py`, `atelje_codex.py`, `atelje_grok.py`, `atelje_profile_art.py`, `pack_usage.py` | Art pipeline: cuts photo-motion frames out of your stage photograph and packs `art.bin` for the firmware. Needs your own art |
| `firmware/` | `workroom.c` (LVGL app on top of Waveshare's BSP), `atelje_audio.h` (a synthesized knock sound), `build.py` |
| `fixtures/` | Made-up demo readings |
| `docs/` | [Firmware build](docs/firmware.md), [data sources](docs/data-sources.md), demo screenshots |
| `art/` | Where your own artwork goes (empty on purpose) |

## Firmware

See [docs/firmware.md](docs/firmware.md). In short: build Waveshare's `08_lvgl_display_panel` example once,
run `host/pack_usage.py` to generate `art.bin` and headers from your own art, then `firmware/build.py`
relinks `workroom.c` plus the art into a flashable `workroom.bin`.

## Running the bridge

```sh
export ATELJE_SERIAL_PORT=/dev/cu.usbmodemXXXX     # your board's port
python host/bridge.py
```

`host/restart_bridge.py` restarts a running bridge so that newly exported environment variables are picked up.

The bridge asks the board what it can do (`?`), then syncs 22 JPEG pages (11 per theme) with `SYNC22`,
`PAGE22`/`PULL22` and `COMMIT22`, and polls the local VibePulse tokenserver for a waiting Codex approval
(`ATTENTION`, `KNOCK`). Pages are re-rendered about once a minute, and `SNAPSHOT` marks a saved rather than live reading on the panel.

### Data sources and environment variables (names only, never commit values)

| Variable | Purpose |
|---|---|
| `ATELJE_SERIAL_PORT` | Serial port of the board (required for the bridge) |
| `ATELJE_STATE_DIR` | Runtime state: lock, saved readings, SQLite, preview pages (default `./state`) |
| `ATELJE_ART_DIR` | Your artwork and logos (default `./art`) |
| `ATELJE_FONT_DIR` | Extra font directory, searched first |
| `ATELJE_TZ` | Time zone for timestamps (default `UTC`) |
| `ATELJE_DEMO=1` | Use the fixtures instead of live data |
| `VIBEPULSE_REPO` | VibePulse checkout used for the optional Grok helper (default: this repository) |
| `ELEVENLABS_API_KEY` | ElevenLabs subscription usage (key needs the *User: Read* permission) |
| `OPENROUTER_MANAGEMENT_KEY` | OpenRouter credits (or set `OPENPULSE_PORT` to read a local OpenPulse instead) |
| `ANTHROPIC_ADMIN_API_KEY` | Claude Console organization cost report |
| `OPENAI_ADMIN_KEY` | OpenAI organization cost report |
| `PANEL_GITHUB_TOKEN`, `PANEL_GITHUB_USER` or `PANEL_GITHUB_ORG` | GitHub Actions minutes |
| `PANEL_VERCEL_TOKEN`, `PANEL_VERCEL_TEAM_ID`, `PANEL_VERCEL_TRANSFER_SKU` | Vercel data transfer |

Claude Code and Codex quotas come from the VibePulse tokenserver on `127.0.0.1:8737`
(`python3 tools/tokenserver/tokenserver.py` from the repository root). Details and limits are in
[docs/data-sources.md](docs/data-sources.md).

## Licence

MIT, see [LICENSE](LICENSE). Third-party notes are in [NOTICE.md](NOTICE.md).
