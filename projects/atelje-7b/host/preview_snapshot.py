"""Export display data for the private loopback preview after a hardware acknowledgement."""
import base64
import json
import logging
import os
import tempfile
from pathlib import Path


def _publish(folder, name, payload):
    temporary = None
    try:
        folder.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(payload, stream, separators=(",", ":"), allow_nan=False)
        os.replace(temporary, folder / name)
    except (OSError, ValueError) as exc:
        logging.warning("Local web preview update failed: %s", type(exc).__name__)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def publish_pages(folder, jpeg_pages, *, atelier=False):
    if len(jpeg_pages) == 22:
        _publish(folder, "live-atelje.json" if atelier else "live-usage.json", [
            "data:image/jpeg;base64," + base64.b64encode(page).decode("ascii")
            for page in jpeg_pages
        ])


def publish_attention(folder, provider, valid_until):
    if provider in ("claude", "codex", "none"):
        _publish(folder, "attention.json", {"provider":provider, "valid_until":valid_until})
