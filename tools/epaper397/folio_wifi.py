"""Serve Folio readings on a trusted LAN, or pair the panel over USB."""

import argparse
import getpass
import ipaddress
import struct
import time
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer

import serial

from . import folio_host as folio
from . import usb_host as paper


def address(value):
    ip = ipaddress.IPv4Address(value)
    if not any(
        ip in net
        for net in map(
            ipaddress.ip_network,
            ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8"),
        )
    ):
        raise ValueError("Choose a private LAN IPv4 address")
    return str(ip)


class Bridge(BaseHTTPRequestHandler):
    timeout = 5

    def do_GET(self):
        if self.path != "/folio/v1":
            self.send_error(404)
            return
        tokens = paper.get_json(self.server.source + "/api/tokens")
        now = time.time()
        snapshot = paper.retain_reset_deadlines(
            {"tokens": tokens, "tokens_snapshot_at": now}, self.server.previous
        )
        self.server.previous = snapshot
        try:
            grok = folio.grok()
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            grok = None
        records = (
            folio.weekly(snapshot, "codex", now),
            grok,
            folio.weekly(snapshot, "claude", now),
        )
        body = b"FOL1" + b"".join(folio.encode_reading(r) or bytes(80) for r in records)
        body += struct.pack("<I", zlib.crc32(body))
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def pair(host, port_name):
    if ipaddress.ip_address(host).is_loopback:
        raise ValueError("Use the Mac's LAN address when pairing")
    dev = serial.Serial(None, 115200, timeout=0.4, write_timeout=5)
    dev.dtr = dev.rts = False
    dev.port = paper.check_identity(port_name)
    with dev:
        dev.write(b"W")
        folio.expect(dev, "FOLIO WIFI 1 READY")
        ssid = input("2.4 GHz Wi-Fi name: ").encode()
        password = getpass.getpass("Wi-Fi password: ").encode()
        if (
            not 1 <= len(ssid) <= 32
            or not 8 <= len(password) <= 63
            or b"\x00" in ssid + password
        ):
            raise ValueError(
                "Expected a 1–32 byte SSID and an 8–63 byte WPA passphrase"
            )
        data = struct.pack("<33s65s16s", ssid, password, host.encode())
        dev.write(b"K" + data + struct.pack("<I", zlib.crc32(data)))
        folio.expect(dev, "FOLIO WIFI SAVED")
        print("Pairing saved. The panel is restarting.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("serve", "pair"))
    parser.add_argument(
        "--host", required=True, type=address, help="Mac LAN IPv4 address"
    )
    parser.add_argument("--port", help="USB serial device for pairing")
    parser.add_argument("--source", default="http://127.0.0.1:8737")
    args = parser.parse_args()
    if args.action == "pair":
        pair(args.host, args.port)
    else:
        with HTTPServer((args.host, 8738), Bridge) as server:
            server.source = args.source.rstrip("/")
            server.previous = {}
            print(f"Serving Folio on {args.host}:8738", flush=True)
            server.serve_forever()


if __name__ == "__main__":
    main()
