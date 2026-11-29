from pathlib import Path
import sys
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
                    request = urllib.request.Request(
                        url + "/v2", headers={"Host": "foreign.invalid"}
                    )
                    with self.assertRaises(urllib.error.HTTPError) as rejected:
                        urllib.request.urlopen(request, timeout=2)
                    self.assertEqual(rejected.exception.code, 400)
                finally:
                    server.shutdown()
                    worker.join(3)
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

    def test_bind_requires_loopback_or_private_address(self):
        for host in ("0.0.0.0", "8.8.8.8", "224.0.0.1"):
            with self.assertRaises(ValueError):
                wifi.address(host)
