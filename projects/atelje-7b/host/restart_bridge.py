"""Restart this project's usage bridge, inheriting the calling shell's environment."""
import fcntl
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import time

import sys

from paths import STATE, serial_port

WORK = STATE
BRIDGE = Path(__file__).resolve().parent / "bridge.py"
PID_FILE = WORK / "usage-bridge.pid"
RUN_LOCK = WORK / "usage-bridge.lock"
LOG = WORK / "usage-bridge.log"
PYTHON = Path(sys.executable)
PORT = Path(serial_port())


def users(path):
    result = subprocess.run([shutil.which("lsof") or "lsof", "-nP", "-t", "--", str(path)],
                            capture_output=True, text=True)
    if result.returncode not in (0, 1) or result.stderr.strip():
        raise SystemExit(f"Could not check which process uses {path}.")
    return {int(pid) for pid in result.stdout.split()}


def command(pid):
    result = subprocess.run(["/bin/ps", "-ww", "-p", str(pid), "-o", "command="],
                            capture_output=True, text=True)
    if result.returncode == 1 and not result.stderr.strip():
        return []
    result.check_returncode()
    return shlex.split(result.stdout)


def restart():
    if not PYTHON.is_file() or not BRIDGE.is_file() or not PORT.exists():
        raise SystemExit("Check the Python environment, the bridge script and that the board is connected on ATELJE_SERIAL_PORT.")
    old = int(PID_FILE.read_text().strip()) if PID_FILE.exists() else None
    if old is not None and old <= 1:
        raise SystemExit("Invalid process id in the bridge pid file.")
    argv = command(old) if old else []
    lock_owners = users(RUN_LOCK) if RUN_LOCK.exists() else set()
    port_owners = users(PORT)
    if argv:
        if (len(argv) != 3 or argv[1:] != ["-u", str(BRIDGE)]
                or not re.fullmatch(r"python(?:[0-9.]+)?", Path(argv[0]).name, re.IGNORECASE)
                or lock_owners != {old} or port_owners - {old}):
            raise SystemExit("Process, project lock or USB port does not match the registered bridge.")
        os.kill(old, signal.SIGTERM)
        for _ in range(60):
            if not command(old):
                break
            time.sleep(.15)
        else:
            raise SystemExit("The bridge did not exit in time. Check the bridge log.")
    elif port_owners or lock_owners:
        raise SystemExit("Another process holds the USB port or the bridge lock.")

    with LOG.open("ab") as log:
        offset = log.tell()
        proc = subprocess.Popen([str(PYTHON), "-u", str(BRIDGE)], cwd=BRIDGE.parent,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                start_new_session=True)
    tmp = PID_FILE.with_suffix(".new")
    tmp.write_text(str(proc.pid))
    tmp.replace(PID_FILE)
    for _ in range(100):
        if proc.poll() is not None:
            if PID_FILE.read_text().strip() == str(proc.pid):
                PID_FILE.unlink()
            raise SystemExit(f"The bridge exited. See {LOG}.")
        with LOG.open("rb") as log:
            log.seek(offset)
            for line in log:
                if b"WORKROOM " in line and b"USAGE7B " in line and b"syncs=" in line:
                    print(f"Bridge restarted, PID {proc.pid}. The panel confirmed a sync.")
                    return
            offset = log.tell()
        time.sleep(1)
    raise SystemExit(f"Bridge started, PID {proc.pid}. The panel has not confirmed a sync yet. See {LOG}.")


if __name__ == "__main__":
    with (WORK / "usage-bridge-restart.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("A restart is already in progress.") from None
        restart()
