"""Build workroom.bin by reusing a finished build of the Waveshare example (see docs/firmware.md).

Environment:
  ATELJE_REFERENCE_BUILD  the example's ESP-IDF build directory (needs compile_commands.json,
                          project_description.json and build.ninja)
  ATELJE_REFERENCE_SOURCE file name of the example source whose compile command is reused (default: main.c)
  ATELJE_REFERENCE_ELF    ninja target of the example's ELF (default: the only *.elf in the build dir)
  ATELJE_ESPTOOL          esptool command (default: "python -m esptool")

Run `python host/pack_usage.py` first so firmware/art.bin and the generated headers exist.
Unverified outside the author's machine: treat this as a starting point.
"""
from pathlib import Path
import json, os, shlex, subprocess, sys

here = Path(__file__).resolve().parent
build = Path(os.environ['ATELJE_REFERENCE_BUILD']).resolve()
source_name = os.environ.get('ATELJE_REFERENCE_SOURCE', 'main.c')
esptool = shlex.split(os.environ.get('ATELJE_ESPTOOL', f'{sys.executable} -m esptool'))


def run(args, cwd=here):
    subprocess.run(list(map(str, args)), cwd=cwd, check=True)


unit = next(c for c in json.loads((build / 'compile_commands.json').read_text())
            if c['file'].endswith('/' + source_name))
args = shlex.split(unit['command'])
# Ateljé reports the installed PSRAM size; the reference app already links the component.
components = json.loads((build / 'project_description.json').read_text())['build_component_info']
args[1:1] = ['-I', str(Path(components['esp_psram']['dir']) / 'include')]
args[args.index('-o') + 1] = str(here / 'workroom.o')
args[args.index(unit['file'])] = str(here / 'workroom.c')
run(args, build)
(here / 'data.S').write_text('.section .rodata.workroom,"a"\n.balign 16\n.global art\nart:\n.incbin "'
                             + str(here / 'art.bin') + '"\n')
run([args[0], *[x for x in args if x.startswith(('-march=', '-mabi='))], '-c', 'data.S', '-o', 'data.o'])
target = os.environ.get('ATELJE_REFERENCE_ELF') or next(build.glob('*.elf')).name
cmd = subprocess.check_output(['ninja', '-t', 'commands', target], cwd=build, text=True).splitlines()[-1]
link = shlex.split(cmd.split(' && ')[1])
link[link.index('-o') + 1] = str(here / 'workroom.elf')
link = [s for s in link if s not in ('esp-idf/main/libmain.a', '-Wl,--cref') and not s.startswith('-Wl,--Map=')]
idx = link.index('-o')
link[idx:idx] = [str(here / 'workroom.o'), str(here / 'data.o')]
run(link, build)
run([*esptool, '--chip', 'esp32p4', 'elf2image', '--flash_mode', 'dio', '--flash_freq', '80m',
     '--flash_size', '32MB', '--elf-sha256-offset', '0xb0', '--min-rev-full', '300',
     '--max-rev-full', '399', '-o', 'workroom.bin', 'workroom.elf'])
