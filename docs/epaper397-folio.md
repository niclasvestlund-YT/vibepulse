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

## Battery updates over home Wi-Fi

The Mac runs a small HTTP bridge on its private IPv4 address. The panel fetches
weekly readings at boot, five minutes after each attempt, or when you hold the
rocker centre for one second. The radio stops between attempts. The Mac and
bridge must be awake and reachable for a fresh reading. Missing sources leave
their last observation on the panel. Muse works entirely on the panel.

1. Build the Folio target above. For an existing build directory, verify the
   generated partition table shows a 1500 KiB factory app at 0x10000. An older
   local sdkconfig can retain the 1 MiB layout; select “Single factory app
   (large)” under Partition Table in menuconfig and rebuild.
2. On the identified, backed-up 3.97-inch unit, install the new partition table
   **and** app in one USB flash session using the Folio target:
   `idf.py -C firmware/epaper_397_folio -p /dev/cu.usbmodemYOUR_PORT flash`.
   The original Folio layout and the large layout both place the 24 KiB NVS at
   0x9000. Keep the backup and omit erase-flash. An app-only update from the
   original layout leaves the old size limit in place.
3. Stop any USB bridge using this port. With the Python environment from the
   previous section, pair once. Replace the example address with the Mac's
   actual private LAN IPv4 address. Reserve that address in your router or
   pair again if it changes.

   ```sh
   .venv-paper/bin/python -m tools.epaper397.folio_wifi pair --host 192.168.1.20 --port /dev/cu.usbmodemYOUR_PORT
   ```

   Enter the 2.4 GHz WPA2-compatible network name and password in the terminal.
   Pairing writes them to the panel's NVS over USB and restarts the panel.
   The default build stores NVS unencrypted. Pair again to change networks.
4. With the tokenserver running, start the bridge on the same Mac:

   ```sh
   .venv-paper/bin/python -m tools.epaper397.folio_wifi serve --host 192.168.1.20
   ```

   Keep this process running. Hosts that can reach TCP port 8738 can read the
   quota percentages and timestamps. Use a trusted LAN with no router port
   forwarding. The firmware initiates the connection. Wi-Fi updates readings;
   firmware installation uses USB.
5. Unplug USB, hold the rocker centre and check for a GET in the bridge terminal.
   Compare “Last reading” with a fresh source observation. Turn off the bridge
   and browse all four profiles, then restart it and request another sync.

## Folio 1.4 recovery and checks

Keep the first backup before pairing. Treat full-flash or NVS backups made
after pairing as credentials. To boot with Wi-Fi disabled for one session,
hold the rocker centre before applying power and release after the boot image.
The USB bridge can still connect. To forget Wi-Fi, or to remove a single
saved observation with an incorrect timestamp, use the corresponding command:

```sh
.venv-paper/bin/python -m tools.epaper397.folio_wifi unpair --port /dev/cu.usbmodemYOUR_PORT
.venv-paper/bin/python -m tools.epaper397.folio_wifi clear --profile codex --port /dev/cu.usbmodemYOUR_PORT
```

Unpair restarts the panel and retains all readings. Clear takes one of
`codex`, `grok` or `claude`. Correct the source first so the next fetch can
supply a valid reading. The USB status query `C` reports the minimum heap
and the Wi-Fi task's stack low-water mark in bytes (zero if there is no task).

On a manual sync, the panel reports connection failure, a missing reading,
or success for the visible profile. An unchanged valid reading can succeed:
the displayed observation time always comes from the source. Muse reports
whether the bridge was reachable. Wi-Fi honours the tokenserver's explicit
freshness flag and rejects future Codex/Claude observations. The v2 bridge
includes the Mac's clock. Once received, the panel advances it through radio
outages and marks a known elapsed reset with **WINDOW ENDED**. Old saved
records acquire the numeric deadline on their next valid update. A power
cycle requires a new clock sample before this indicator is available.

To test the automatic poll, leave the bridge running for at least five
minutes after the last manual attempt finishes. Watch the request log and
compare the observation time with the source. Measure battery life and
the heap and stack low-water marks on the physical unit.

When the tokenserver has no usable Claude weekly quota, the Mac Wi-Fi bridge
tries the Claude Desktop usage cache for the organization in the latest local
plan-history sample. It accepts the general seven-day quota from an unexpired
window observed within the past 24 hours. “Last reading” remains the app's
observation time. Grok likewise reflects the Grok Bot app's own observation.

Folio 1.5 adds a Fable weekly meter beneath the overall Claude weekly quota.
Each meter uses its own reported reset time, rounded to the tokenserver's
minute resolution. The Wi-Fi bridge serves older firmware on v1/v2 and adds
a fourth saved observation on v3 for Fable. The Claude Desktop fallback
supplies the overall quota only. The USB bridge also negotiates support for
the extra record. Firmware 1.4 and 1.5 use a single factory app partition
and support USB firmware installation. Profile readings update over Wi-Fi.
