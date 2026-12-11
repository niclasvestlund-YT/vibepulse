"""Build the Ateljé firmware from a clean checkout: pack the art, then run idf.py.

    . ~/esp/esp-idf-v5.5.5/export.sh          # ESP-IDF environment (any shell where idf.py works)
    .venv/bin/python firmware/build.py         # run with the host venv (Pillow, NumPy, OpenCV, SciPy)

Options:
    --art {niclas,open}  bundled art set (same as ATELJE_ART; default niclas, which is not MIT)
    --art-dir DIR    use your own art folder (same as ATELJE_ART_DIR)
    --flash PORT     flash bootloader, partition table and app to the board on PORT afterwards
    --skip-art       reuse firmware/main/generated/ as it is

Output: firmware/build/workroom.bin (app) and firmware/main/generated/art.bin (packed pages and
motion frames, linked into the app). idf.py is started with ESP-IDF's own Python, so this script
can run from the host venv.
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

FIRMWARE = Path(__file__).resolve().parent
ROOT = FIRMWARE.parent


def idf_command():
    idf_path = os.environ.get('IDF_PATH')
    idf_python = os.environ.get('IDF_PYTHON_ENV_PATH')
    if not idf_path or not idf_python:
        raise SystemExit('ESP-IDF is not active. Run: . ~/esp/esp-idf-v5.5.5/export.sh  (see docs/firmware.md)')
    python = Path(idf_python) / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    return [str(python), str(Path(idf_path) / 'tools' / 'idf.py')]


def run(args, **kwargs):
    print('+', ' '.join(map(str, args)), flush=True)
    subprocess.run(list(map(str, args)), check=True, **kwargs)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--art', choices=('niclas', 'open'))
    parser.add_argument('--art-dir', type=Path)
    parser.add_argument('--flash', metavar='PORT')
    parser.add_argument('--skip-art', action='store_true')
    options = parser.parse_args()
    idf = idf_command()
    env = dict(os.environ)
    if options.art:
        env['ATELJE_ART'] = options.art
    if options.art_dir:
        env['ATELJE_ART_DIR'] = str(options.art_dir.resolve())
    if not options.skip_art:
        run([sys.executable, ROOT / 'host' / 'pack_usage.py'], env=env)
    if not (FIRMWARE / 'sdkconfig').exists():
        run([*idf, 'set-target', 'esp32p4'], cwd=FIRMWARE)
    run([*idf, 'build'], cwd=FIRMWARE)
    app = FIRMWARE / 'build' / 'workroom.bin'
    art = FIRMWARE / 'main' / 'generated' / 'art.bin'
    print(f'app  {app}  {app.stat().st_size:,} bytes')
    print(f'art  {art}  {art.stat().st_size:,} bytes (linked into the app)')
    if options.flash:
        run([*idf, '-p', options.flash, 'flash'], cwd=FIRMWARE)


if __name__ == '__main__':
    main()
