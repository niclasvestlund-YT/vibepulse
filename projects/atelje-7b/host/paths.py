"""Where Ateljé reads and writes files. Every location can be overridden.

ATELJE_STATE_DIR   runtime state (lock, saved readings, SQLite, preview pages). Default: ./state
ATELJE_ART         which bundled art set: niclas (default, not MIT, see art-niclas/LICENSE) or open (MIT)
ATELJE_ART_DIR     any artwork folder: stage, optional light stage, logos, profile.json. Overrides ATELJE_ART
ATELJE_FONT_DIR    extra font directory searched first (os.pathsep separated)
ATELJE_SERIAL_PORT serial port of the board, for example /dev/cu.usbmodemXXXX or COM5
ATELJE_DEMO=1      use the made-up readings in ./fixtures (logos stay placeholders)
VIBEPULSE_REPO     optional VibePulse checkout (Grok quota helper); default: this repository
"""
import os
from pathlib import Path

HOST = Path(__file__).resolve().parent
ROOT = HOST.parent
FIXTURES = ROOT / 'fixtures'
DEMO = os.environ.get('ATELJE_DEMO') == '1'
STATE = Path(os.environ.get('ATELJE_STATE_DIR', ROOT / 'state'))
ART_SET = os.environ.get('ATELJE_ART', 'niclas')
if ART_SET not in ('niclas', 'open'):
    raise SystemExit("ATELJE_ART must be 'niclas' or 'open'")
ART = Path(os.environ.get('ATELJE_ART_DIR') or ROOT / ('art-open' if ART_SET == 'open' else 'art-niclas'))
REPO = Path(os.environ.get('VIBEPULSE_REPO', ROOT.parents[1]))
SERIAL_PORT = os.environ.get('ATELJE_SERIAL_PORT', '')
STATE.mkdir(parents=True, exist_ok=True)


def art_profile():
    """Figure geometry for the active art set. Missing keys fall back to the built-in values."""
    import json
    try:
        return json.loads((ART / 'profile.json').read_text())
    except (OSError, ValueError):
        return {}


def bot_shares_path():
    """Real per-bot report if you supply one in the state dir, otherwise the demo fixture."""
    real = STATE / 'grok-bot-shares.json'
    return FIXTURES / 'demo-grok-bot-shares.json' if DEMO or not real.is_file() else real


def serial_port():
    if not SERIAL_PORT:
        raise SystemExit('Set ATELJE_SERIAL_PORT to the board serial port, e.g. /dev/cu.usbmodemXXXX or COM5.')
    return SERIAL_PORT
