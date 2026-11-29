# Four profiles on VibePulse Paper

![Codex, Grok Bot, Claude Code and Muse in their resting poses](img/epaper397/folio.png)

Folio is an optional firmware for the [Waveshare ESP32-S3-ePaper-3.97-Kit](waveshare-397-epaper.md). Turn the rocker either way to browse four profiles. Codex turns, Grok looks in the direction of travel, Claude waves and Muse blinks. Press the rocker to return to Codex.

| Profile | Reading |
| --- | --- |
| Codex and Claude Code | Weekly quota from the existing VibePulse tokenserver, with reset and observation times |
| Grok Bot | The active team's weekly observation from the Grok Bot macOS app cache, when available |
| Muse | Animated portrait |

The latest valid reading for each quota profile is stored in the panel's NVS. With battery power the rocker and animations work after USB is unplugged. The saved screen shows the observation and reset dates in the host's local time zone. A never-synced profile says **Waiting for data**. Offline readings can outlive their quota window.

## Build

Use the Folio target with ESP-IDF 5.5.2:

```sh
. "$HOME/esp/esp-idf/export.sh"
idf.py -C firmware/epaper_397_folio -DIDF_TARGET=esp32s3 build
```

For USB installation, use the hardware identification and backup procedure in the [Paper guide](waveshare-397-epaper.md) and select the Folio build directory. Switching editions changes the application on the board.

## Connect a Mac

With Folio firmware running and the VibePulse tokenserver started, run the bridge from the repository root:

```sh
python3.12 -m venv .venv-paper
.venv-paper/bin/pip install -r tools/epaper397/requirements.txt
.venv-paper/bin/python -m tools.epaper397.folio_host --port /dev/cu.usbmodemYOUR_PORT
```

The bridge checks the Folio protocol greeting before sending readings. Its default tokenserver URL is `http://127.0.0.1:8737`. Use `--url` for another configured local port. Run the bridge again after reconnecting USB. The Folio protocol also supports the filmed 1.3.2 prototype. That prototype's USB feed used a separate Codex source, so its quota window may differ.

The bundled preview uses waiting states. Profile names and third-party marks identify the services shown.
