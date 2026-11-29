"""USB host for the four-profile e-paper firmware (FOLIO 1.3.2)."""

import argparse
import base64
import json
import math
import struct
import time
import zlib
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import serial
from PIL import Image, ImageDraw
from . import render as ui
from . import usb_host as paper

SUPPORT = Path.home() / "Library/Application Support"


def read(path):
    return json.loads(path.read_bytes())


def stamp(epoch, fmt):
    return datetime.fromtimestamp(epoch).strftime(fmt)


def grok():
    folder = SUPPORT / "Grok Bot/sand-client-persistence"

    def blob(key):
        name = (
            base64.b32encode(("sand.client.slice." + key).encode())
            .decode()
            .lower()
            .rstrip("=")
        )
        return read(folder / (name + ".blob"))["value"]

    account = blob("client-meta.account-slot")
    entry = blob("account." + quote(account, safe="") + ".weekly-usage.cache")
    if entry["kind"] != "present" or entry["expiresAtMs"] / 1000 <= time.time():
        return None
    r = entry["reading"]
    u = r["usage"]
    if not u["hasNonZeroIncludedLimit"] or entry.get("selectedTeamId") != u.get(
        "readForTeamId"
    ):
        return None
    return (
        "Weekly",
        u["percentUsed"],
        u["nextResetMs"] / 1000,
        r["readAtMs"] / 1000,
        "App reading",
    )


def render(record):
    im = Image.new("L", (368, 384), 255)
    d = ImageDraw.Draw(im)

    def text(x, y, val, sz, bold=False, right=False):
        f = ui.font(sz, bold=bold)
        d.text((x, y), val, font=f, fill=0, anchor="rt" if right else "lt")

    label, pct, reset, seen, _ = record
    text(16, 22, label.upper() + " QUOTA USED", 20)
    text(10, 66, f"{pct:.0f}%", 89, True)
    d.rounded_rectangle((16, 168, 354, 180), radius=6, outline=0, width=2)
    if pct:
        d.rounded_rectangle(
            (16, 168, 16 + max(1, round(338 * pct / 100)), 180), radius=6, fill=0
        )
    duration = "—"
    if reset:
        minutes = max(0, math.ceil((reset - time.time()) / 60))
        hours, minutes = divmod(minutes, 60)
        days, hours = divmod(hours, 24)
        duration = f"{days}d {hours}h" if days else f"{hours}h {minutes}m"
    text(16, 191, "Resets in", 24)
    text(354, 190, duration, 32, True, True)
    for y, title, value in [
        (231, "Reset date", stamp(reset, "%b %d · %H:%M") if reset else "—"),
        (313, "Last reading", stamp(seen, "%b %d · %H:%M")),
    ]:
        d.line((16, y, 354, y), fill=0)
        text(16, y + 10, title, 21, True)
        text(14, y + 37, value, 32, True)
    return (
        im.point(lambda v: 255 if v > 143 else 0, "1")
        .transpose(Image.Transpose.ROTATE_180)
        .tobytes()
    )


def expect(port, prefix):
    end = time.monotonic() + 9
    while time.monotonic() < end:
        line = port.readline().decode("ascii", "replace").strip()
        if line.startswith(prefix):
            return line
    raise IOError(f"No acknowledgement for {prefix}")


def weekly(data, provider, now, *, max_age=180):
    percent, seen, reset, _, stale = paper.quota(data, provider, now, max_age=max_age)
    if stale or percent is None:
        return None
    return "Weekly", percent, reset, seen, "Synced"


def fable(data, now):
    tokens = data.get("tokens") or {}
    if tokens.get("claudeModelWeekLabel") != "FABLE · WEEK":
        return None
    return weekly(data, "claudeModel", now, max_age=None)


def encode_reading(record):
    now = time.time()
    if record:
        label, percent, reset, seen, _ = record
        if not (
            paper.number(percent)
            and 0 <= percent <= 100
            and paper.number(seen)
            and 0 < seen <= now + 90
            and (reset is None or (paper.number(reset) and reset > now))
        ):
            record = None
    if not record:
        return None
    delta = int(reset) - int(seen) if reset else 0
    return struct.pack(
        "<IB24s24s24s3s",
        int(seen),
        round(percent),
        (label.upper() + " QUOTA USED").encode("ascii"),
        stamp(seen, "%b %d %Y, %H:%M").encode("ascii"),
        stamp(reset, "%b %d %Y, %H:%M").encode("ascii") if reset else b"-",
        (delta if 0 < delta < 1 << 24 else 0).to_bytes(3, "little"),
    )


def send(port, index, record):
    reading = encode_reading(record)
    if reading is None:
        if index < 3:
            port.write(bytes([ord("0") + index]))
        return
    checksum = zlib.crc32(reading)
    port.write(b"S" + struct.pack("<II", index, checksum) + reading)
    reply = expect(port, (f"SAVED {index} {checksum:08x}", f"OLDER {index}"))
    if reply.startswith("OLDER"):
        if index < 3:
            port.write(bytes([ord("0") + index]))
        return
    if index == 3:
        return
    raw = render(record)
    crc = zlib.crc32(raw)
    port.write(b"~" + struct.pack("<IIII", 0x324C4F46, index, len(raw), crc))
    for offset in range(0, len(raw), 512):
        expect(port, "NEXT")
        port.write(raw[offset : offset + 512])
    expect(port, f"TILE {index} {crc:08x} ")


def run(port_name, url):
    device = serial.Serial(None, 115200, timeout=0.4, write_timeout=5)
    device.dtr = device.rts = False
    device.port = paper.check_identity(port_name)
    with device:
        device.write(b"?")
        greeting = expect(device, ("FOLIO 1.3.2 status page=", "FOLIO 1.4.0 status page=", "FOLIO 1.5.0 status page="))
        previous = {}
        while True:
            tokens = paper.get_json(url.rstrip("/") + "/api/tokens")
            now = time.time()
            previous = paper.retain_reset_deadlines(
                {"tokens": tokens, "tokens_snapshot_at": now}, previous
            )
            try:
                local_grok = grok()
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                local_grok = None
            for index, record in enumerate(
                (
                    weekly(previous, "codex", now),
                    local_grok,
                    weekly(previous, "claude", now),
                )
            ):
                send(device, index, record)
            if greeting.startswith("FOLIO 1.5.0 "):
                send(device, 3, fable(previous, now))
            time.sleep(30)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="USB serial port of the profile display")
    parser.add_argument("--url", default="http://127.0.0.1:8737")
    args = parser.parse_args()
    try:
        run(args.port, args.url)
    except (OSError, RuntimeError) as exc:
        parser.exit(1, f"Folio: {exc}\n")
