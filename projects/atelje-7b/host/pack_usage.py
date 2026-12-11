"""Pack the board fallback (art.bin, offsets.h, usage.h, atelje_atlas.h) from the saved readings, then the photo poses.

Needs your own art in ATELJE_ART_DIR; see art/README.md."""
import argparse
import json
from pathlib import Path

from atelje_atlas import export
from service_panel import current_services
from paths import ROOT, STATE
from usage import create, jpeg, read
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--output-dir', type=Path, default=ROOT / 'firmware')
destination = parser.parse_args().output_dir
destination.mkdir(parents=True, exist_ok=True)
snapshot = STATE / 'quota-snapshot.json'
timestamp, windows = json.loads(snapshot.read_text()) if snapshot.is_file() else read()
services = current_services()
assets = []
for daylight in (False, True):
    theme = create(timestamp, windows, daylight, services=services,
                   include_directory=True, atelier=True, now=timestamp)
    if len(theme) != 11:
        raise ValueError('Each theme requires eleven images for the board sync protocol')
    assets.extend(jpeg(image) for image in theme)
(destination / 'usage.h').write_text('#define USAGE_START 0\n')
export(destination, assets)
parts = []
with (destination / 'art.bin').open('wb') as packed:
    for asset in assets:
        packed.write(b'\x00' * (-packed.tell() % 4))
        parts.append((packed.tell(), len(asset)))
        packed.write(asset)
entries = ',\n'.join(f'    {{{offset},{length}}}' for offset, length in parts)
(destination / 'offsets.h').write_text('static const unsigned parts[][2]={\n'+entries+'\n};\n')
print(f'{len(assets)} images, {(destination/"art.bin").stat().st_size:,} bytes, saved reading {timestamp:g}')
