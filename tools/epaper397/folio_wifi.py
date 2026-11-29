"""Serve Folio readings on a trusted LAN, or pair the panel over USB."""

import argparse
import getpass
import ipaddress
import struct
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import serial

from . import claude_desktop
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
        host, port = self.server.server_address[:2]
        if self.headers.get_all("Host") != [f"{host}:{port}"]:
            self.send_error(400)
            return
        if self.path not in ("/folio/v1", "/folio/v2", "/folio/v3"):
            self.send_error(404)
            return
        with self.server.snapshot_lock:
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
            folio.weekly(snapshot, "codex", now, max_age=None),
            grok,
            folio.weekly(snapshot, "claude", now, max_age=None)
            or claude_desktop.weekly(folio.SUPPORT, now),
        )
        header = b"FOL1"
        if self.path == "/folio/v2":
            header = struct.pack("<4sI", b"FOL2", int(now))
        elif self.path == "/folio/v3":
            header = struct.pack("<4sI", b"FOL3", int(now))
            records += (folio.fable(snapshot, now),)
        body = header + b"".join(folio.encode_reading(r) or bytes(80) for r in records)
        body += struct.pack("<I", zlib.crc32(body))
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def configure(action, host, port_name, profile):
    if action == "pair" and ipaddress.ip_address(host).is_loopback:
        raise ValueError("Use the Mac's LAN address when pairing")
    dev = serial.Serial(None, 115200, timeout=0.4, write_timeout=5)
    dev.dtr = dev.rts = False
    dev.port = paper.check_identity(port_name)
    with dev:
        dev.write(b"W")
        folio.expect(dev, "FOLIO WIFI 1 READY")
        if action != "pair":
            dev.write(b"?")
            folio.expect(dev, ("FOLIO 1.4.0 status page=", "FOLIO 1.5.0 status page="))
            if action == "unpair":
                dev.write(b"!UNPAIR")
                folio.expect(dev, "FOLIO UNPAIRED")
            else:
                dev.write(
                    b"!CLEAR" + bytes([("codex", "grok", "claude").index(profile)])
                )
                folio.expect(dev, "FOLIO CLEARED")
            return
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
    parser.add_argument("action", choices=("serve", "pair", "unpair", "clear"))
    parser.add_argument("--host", type=address, help="Mac LAN IPv4 address")
    parser.add_argument("--port", help="USB serial device for pairing")
    parser.add_argument("--source", default="http://127.0.0.1:8737")
    parser.add_argument("--profile", choices=("codex", "grok", "claude"))
    args = parser.parse_args()
    if args.action in ("serve", "pair") and not args.host:
        parser.error("--host is required for serve and pair")
    if args.action == "clear" and not args.profile:
        parser.error("clear requires --profile")
    if args.action != "serve":
        configure(args.action, args.host, args.port, args.profile)
    else:
        with ThreadingHTTPServer((args.host, 8738), Bridge) as server:
            server.source = args.source.rstrip("/")
            server.previous = {}
            server.snapshot_lock = threading.Lock()
            print(f"Serving Folio on {args.host}:8738", flush=True)
            server.serve_forever()


if __name__ == "__main__":
    main()
