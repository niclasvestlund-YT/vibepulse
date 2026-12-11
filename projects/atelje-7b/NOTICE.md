# Notice

## What is deliberately not in this repository

* **Brand marks and wordmarks** of Anthropic/Claude, OpenAI/Codex, xAI/Grok, OpenRouter, GitHub, Vercel and
  ElevenLabs. The renderer draws a neutral rounded-square placeholder with the service's initial instead.
  If you want the real marks, add them yourself under `art/logos/` (see `art/README.md`) and check each
  owner's brand guidelines first.
* **The author's studio photograph and character artwork**, and the firmware art blob built from it.
* **Real account data**: usage snapshots, billing observations, per-bot usage reports, avatars.
* **Binary firmware images** and a flash backup of the board.

## Photo-motion code

`host/atelje_claude.py`, `atelje_codex.py`, `atelje_grok.py`, `atelje_atlas.py` and `atelje_profile_art.py` contain
no artwork. They hold hard-coded crop boxes, silhouette polygons and eye/lid patches that only make sense for the
author's private stage photograph of three small figures, which is not published. With the placeholder stage the
detail pages still render, but the portrait cut-outs do not line up with the placeholder shapes. If you supply your
own photograph of figures that depict third-party characters, check the brand guidelines of those services.

## Third-party components

* **Waveshare ESP32-P4-WIFI6-Touch-LCD-7B examples and BSP**: Apache License 2.0
  (<https://github.com/waveshareteam/ESP32-P4-WIFI6-Touch-LCD-7B>). No Waveshare source is copied here.
  `firmware/workroom.c` is original code that is compiled and linked against a build of Waveshare's
  `08_lvgl_display_panel` example; you fetch that example yourself, see `docs/firmware.md`.
* **ESP-IDF, LVGL, esp_codec_dev, esp_jpeg**: used at build time through that example, under their own licences.
* **Fonts**: nothing is bundled. The renderer uses Avenir Next, Baskerville, Georgia and Arial when it finds them
  on macOS (system fonts, not redistributed), then the IBM Plex fonts that already ship in
  `tools/epaper397/fonts/` of this repository (SIL OFL 1.1), then DejaVu.
* **Python**: Pillow, NumPy, OpenCV (art pipeline only), pyserial.
