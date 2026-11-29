import struct
import threading
import time
import unittest
import urllib.request
import zlib
from http.server import HTTPServer
from unittest.mock import patch

from tools.epaper397 import folio_wifi as wifi


class FolioWifi(unittest.TestCase):
    def test_bridge_sends_zero_usage_and_skips_absent_sources(self):
        now = int(time.time())
        tokens = {
            "v": 2,
            "codexWeekPct": 0,
            "codexWeekObservedAt": now,
            "codexWeekResetMin": 20,
            "codexWeekStale": False,
        }
        with HTTPServer(("127.0.0.1", 0), wifi.Bridge) as server:
            server.source = "http://localhost"
            server.previous = {}
            with (
                patch.object(wifi.paper, "get_json", return_value=tokens),
                patch.object(wifi.folio, "grok", side_effect=FileNotFoundError),
            ):
                worker = threading.Thread(target=server.handle_request)
                worker.start()
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{server.server_port}/folio/v1", timeout=3
                ) as response:
                    data = response.read()
                worker.join(3)
        self.assertEqual(len(data), 248)
        self.assertEqual(data[:4], b"FOL1")
        self.assertEqual(struct.unpack_from("<IB", data, 4), (now, 0))
        self.assertEqual(data[84:244], bytes(160))
        self.assertEqual(data[244:], struct.pack("<I", zlib.crc32(data[:244])))

    def test_bind_requires_loopback_or_private_address(self):
        for host in ("0.0.0.0", "8.8.8.8", "224.0.0.1"):
            with self.assertRaises(ValueError):
                wifi.address(host)
