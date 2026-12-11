"""Render every page with made-up demo data. No board, no accounts, no network.

    python host/render_demo.py [output_dir]      # default: ./demo-pages

Writes dark-NN.png and light-NN.png (1024x600), 11 pages per theme.
"""
import os
import sys
from pathlib import Path

os.environ['ATELJE_DEMO'] = '1'

from service_panel import current_services, display_services  # noqa: E402
from usage import create, read  # noqa: E402

out = Path(sys.argv[1] if len(sys.argv) > 1 else 'demo-pages')
out.mkdir(parents=True, exist_ok=True)
t, windows = read()
services = display_services(current_services(), t)
for light in (False, True):
    pages = create(t, windows, light, services=services, include_directory=True, atelier=True, now=t)
    for i, page in enumerate(pages):
        page.save(out / f"{'light' if light else 'dark'}-{i:02d}.png")
print(f'Wrote {2 * len(pages)} pages to {out}')
