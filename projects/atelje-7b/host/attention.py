"""Read only the provider and time left on a live local VibePulse hook."""
from http.client import HTTPConnection, HTTPException
import json
import re
from hashlib import sha256
from typing import NamedTuple
from time import monotonic

MAX_LEASE_MS = 12000
POLL_INTERVAL = 3

class Attention(NamedTuple):
    provider: str
    deadline: float
    event_id: str

IDLE = Attention("none", 0, "")


def local_json(path):
    connection = HTTPConnection("127.0.0.1", 8737, timeout=1)
    try:
        connection.request("GET", path)
        reply = connection.getresponse()
        if reply.status != 200:
            raise ValueError("unavailable")
        body = reply.read(65537)
        if len(body) > 65536:
            raise ValueError("oversized")
        result = json.loads(body)
        if not isinstance(result, dict):
            raise ValueError("invalid response")
        return result
    finally:
        connection.close()


def read_attention(fetch=local_json):
    """Return a short-lived provider indication. Never copy decision contents."""
    started = monotonic()
    try:
        status = fetch("/api/agent-status")
        pending = status.get("pending")
        if status.get("v") != 2 or not isinstance(pending, dict):
            return IDLE
        if pending.get("kind") not in ("question", "approval"):
            return IDLE
        left = pending.get("expires_in_ms")
        hold = pending.get("hold_ms")
        if type(left) is not int or type(hold) is not int or not 0 < left <= hold <= 0xffffffff:
            return IDLE
        provider = pending.get("provider")
        digest = pending.get("view_sha256")
        # Explicit-provider v2. The old unsigned/ambiguous Claude format is not used here.
        if (provider not in ("claude", "codex") or not isinstance(digest, str)
                or re.fullmatch("[0-9a-f]{64}", digest) is None):
            return IDLE
        request_id = pending.get("request_id")
        if not isinstance(request_id, str) or not re.fullmatch("[A-Za-z0-9_-]{22}", request_id):
            return IDLE
        stable = {k:v for k,v in pending.items() if k not in ("expires_in_ms", "view_sha256")}
        canonical = json.dumps(stable,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False)
        if sha256(canonical.encode()).hexdigest() != digest:
            return IDLE
        info = fetch("/")
        consent = info.get("interactions")
        if (info.get("service") != "torget-tokenserver" or not isinstance(consent, dict)
                or consent.get(provider) is not True):
            return IDLE
        # Deduct HTTP latency, starting before the status request.
        deadline = started + min(left, MAX_LEASE_MS) / 1000
        event_id = sha256(request_id.encode("ascii")).hexdigest()[:32]
        return Attention(provider, deadline, event_id) if deadline > monotonic() else IDLE
    except (OSError, HTTPException, ValueError, TypeError, RecursionError):
        return IDLE
