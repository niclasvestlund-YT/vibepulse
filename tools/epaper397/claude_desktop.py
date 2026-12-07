"""Read the last observed weekly quota from Claude Desktop's local usage cache."""

import hashlib
import json
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from uuid import UUID

import zstandard

from .usb_host import number


def weekly(support, now):
    root = support / "Claude"
    try:
        with (root / "plan-usage-history.json").open("rb") as history:
            sample = json.loads(history.read(4 * 1024 * 1024 + 1))["samples"][-1]
        org = UUID(sample["org"])
    except (OSError, ValueError, IndexError, TypeError, KeyError, AttributeError):
        return None
    readings = []
    # Settings and the plan popover cache the same quota under different URLs.
    for suffix in (
        "",
        "?via=plan",
        "?skip_spend=1",
        "?cedar_ember=1&skip_spend=1",
        "?starry_waterfall=code_usage_band&skip_spend=1",
    ):
        key = f"1/0/https://claude.ai/api/organizations/{org}/usage{suffix}".encode()
        name = hashlib.sha1(key).digest()[:8][::-1].hex() + "_0"
        try:
            with (root / "Cache/Cache_Data" / name).open("rb") as cache:
                entry = cache.read(1048577)
            if len(entry) > 1048576 or not entry.startswith(key, 24):
                continue
            body = entry[24 + len(key) :]
            date = re.search(rb"\x00date:\s*([^\x00]+)\x00", body, re.I)
            if not date or not body.startswith(b"\x28\xb5\x2f\xfd"):
                continue
            seen = parsedate_to_datetime(date[1].decode("ascii")).timestamp()
            if not 0 <= now - seen < 86400:
                continue
            # Chromium appends response metadata after the first zstd frame.
            decoder = zstandard.ZstdDecompressor()
            size = zstandard.frame_content_size(body)
            if size > 65536:
                continue
            raw = decoder.decompress(body, max_output_size=65536)
            window = json.loads(raw)["seven_day"]
            reset = datetime.fromisoformat(window["resets_at"].replace("Z", "+00:00"))
            pct = window["utilization"]
            if (
                reset.tzinfo
                and reset.timestamp() > now
                and number(pct)
                and 0 <= pct <= 100
            ):
                readings.append((seen, pct, reset.timestamp()))
        except (
            OSError,
            ValueError,
            TypeError,
            IndexError,
            KeyError,
            AttributeError,
            OverflowError,
            zstandard.ZstdError,
        ):
            continue
    if readings:
        seen, pct, reset = max(readings)
        return "Weekly", pct, reset, seen, "App reading"
    return None
