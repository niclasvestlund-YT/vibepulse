from pathlib import Path
import sys
import hashlib
import json
import tempfile
from email.utils import formatdate
import zstandard
import socket
import struct
import threading
import time
import unittest
import urllib.error
import urllib.request
import zlib
from http.server import ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.epaper397 import folio_wifi as wifi


class FolioWifi(unittest.TestCase):
    def test_bridge_sends_zero_usage_and_skips_absent_sources(self):
        now = int(time.time())
        tokens = {
            "v": 2,
            "claudeModelWeekLabel": "FABLE · WEEK",
            "claudeModelWeekPct": 26,
            "claudeModelWeekObservedAt": now,
            "claudeModelWeekResetMin": 32,
            "claudeModelWeekStale": False,
            "codexWeekPct": 0,
            "codexWeekObservedAt": now - 240,
            "codexWeekResetMin": 20,
            "codexWeekStale": False,
        }
        with ThreadingHTTPServer(("127.0.0.1", 0), wifi.Bridge) as server:
            server.source = "http://localhost"
            server.previous = {}
            server.snapshot_lock = threading.Lock()
            with (
                patch.object(wifi.paper, "get_json", return_value=tokens),
                patch.object(wifi.folio, "grok", side_effect=FileNotFoundError),
                patch.object(wifi.claude_desktop, "weekly", return_value=None),
            ):
                worker = threading.Thread(target=server.serve_forever)
                worker.start()
                url = f"http://127.0.0.1:{server.server_port}/folio"
                try:
                    with (
                        socket.create_connection(server.server_address),
                        urllib.request.urlopen(url + "/v1", timeout=2) as response,
                    ):
                        data = response.read()
                    with urllib.request.urlopen(url + "/v2", timeout=2) as response:
                        v2 = response.read()
                    with urllib.request.urlopen(url + "/v3", timeout=2) as response:
                        v3 = response.read()
                    request = urllib.request.Request(
                        url + "/v2", headers={"Host": "foreign.invalid"}
                    )
                    with self.assertRaises(urllib.error.HTTPError) as rejected:
                        urllib.request.urlopen(request, timeout=2)
                    self.assertEqual(rejected.exception.code, 400)
                finally:
                    server.shutdown()
                    worker.join(3)
        self.assertEqual((len(v3), v3[:4]), (332, b"FOL3"))
        self.assertEqual(struct.unpack_from("<IB", v3, 248), (now, 26))
        self.assertGreater(int.from_bytes(v3[325:328], "little"), 0)
        self.assertEqual(v3[-4:], struct.pack("<I", zlib.crc32(v3[:-4])))
        tokens["claudeModelWeekLabel"] = "SONNET · WEEK"
        self.assertIsNone(wifi.folio.fable({"tokens": tokens}, now))
        self.assertEqual(len(v2), 252)
        magic, clock = struct.unpack_from("<4sI", v2)
        self.assertEqual(magic, b"FOL2")
        self.assertGreaterEqual(clock, now)
        self.assertEqual(v2[8:-4], data[4:-4])
        self.assertEqual(v2[-4:], struct.pack("<I", zlib.crc32(v2[:-4])))
        self.assertGreaterEqual(int.from_bytes(v2[85:88], "little"), 1440)
        self.assertEqual(len(data), 248)
        self.assertEqual(data[:4], b"FOL1")
        self.assertEqual(struct.unpack_from("<IB", data, 4), (now - 240, 0))
        self.assertEqual(data[84:244], bytes(160))
        self.assertEqual(data[244:], struct.pack("<I", zlib.crc32(data[:244])))

    def test_desktop_uses_response_time_and_rejects_expired_window(self):
        org = "f0e19e89-77f8-4937-98b2-192c587b182a"
        now = 1795950000
        key = f"1/0/https://claude.ai/api/organizations/{org}/usage?via=plan".encode()
        name = hashlib.sha1(key).digest()[:8][::-1].hex() + "_0"
        with tempfile.TemporaryDirectory() as folder:
            support = Path(folder)
            root = support / "Claude"
            cache = root / "Cache/Cache_Data"
            cache.mkdir(parents=True)
            (root / "plan-usage-history.json").write_text(
                json.dumps({"samples": [{"org": org}]})
            )
            for reset, valid in (
                ("2026-12-01T00:00:00Z", True),
                ("2026-11-27T00:00:00Z", False),
            ):
                data = json.dumps(
                    {"seven_day": {"resets_at": reset, "utilization": 0}}
                ).encode()
                compressed = zstandard.ZstdCompressor().compress(data)
                metadata = (
                    b"\x00date: "
                    + formatdate(now - 300, usegmt=True).encode()
                    + b"\x00"
                )
                (cache / name).write_bytes(bytes(24) + key + compressed + metadata)
                reading = wifi.claude_desktop.weekly(support, now)
                if valid:
                    self.assertEqual((reading[1], reading[3]), (0, now - 300))
                else:
                    self.assertIsNone(reading)

    def test_bind_requires_loopback_or_private_address(self):
        for host in ("0.0.0.0", "8.8.8.8", "224.0.0.1"):
            with self.assertRaises(ValueError):
                wifi.address(host)
