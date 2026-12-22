"""The watches of this machine that run in the background: `swint ls`, `swint stop`, and what `swint` starts.

Each watch keeps three files in FOLDER, named after its run:
  RUN.json   what it watches and what it allows, written by whoever starts it, and how it goes, written by the watch
  RUN.lock   held by the watch for as long as it lives, with its process id in it. Nobody else can hold it, so a watch
             that died, or a machine that restarted, leaves a record whose lock is free
  RUN.log    what the watch prints
A record stays after a restart, so that `swint` can offer to start it again. `swint stop` takes it away, and so does an
operator who ends the watch in the console."""

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from .commands import _write

FOLDER = Path(os.environ.get("SWINT_STATE", Path.home() / ".local" / "state" / "swint")) / "watches"
RUN = re.compile(r"[A-Za-z0-9._:@-]{1,128}")
READY = 20  # seconds to wait for the first answer of swint


def folder():
    FOLDER.mkdir(parents=True, exist_ok=True, mode=0o700)
    return FOLDER


def paths(run):
    if not RUN.fullmatch(run):
        raise ValueError("not the id of a run")
    f = folder()
    return f / f"{run}.json", f / f"{run}.lock", f / f"{run}.log"


def read(run):
    try:
        d = json.loads(paths(run)[0].read_text())
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def note(run, **changes):
    """Adds to the record of a watch, as long as there is one."""
    d = read(run)
    if d is not None:
        _write(paths(run)[0], {**d, **changes})


def forget(run):
    for p in paths(run):
        p.unlink(missing_ok=True)


class Held:
    """The lock of a watch, held by the watch itself."""

    def __init__(self, run):
        import fcntl

        self.file = open(os.open(paths(run)[1], os.O_RDWR | os.O_CREAT, 0o600), "r+")
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.file.close()
            raise ValueError("This session is already watched. `swint ls` shows it.") from None
        self.file.truncate(0)
        self.file.write(str(os.getpid()))
        self.file.flush()

    def close(self):
        self.file.truncate(0)
        self.file.close()


def pid_of(run):
    """The process of a watch that runs, or None. Its pid is only believed while it holds the lock."""
    import fcntl

    try:
        with open(paths(run)[1]) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return None  # nobody holds it
            except BlockingIOError:
                text = f.read().strip()
                return int(text) if text.isdigit() else -1  # -1: it starts at this moment
    except OSError:
        return None


def every():
    """(record, pid or None) of each watch that this machine knows, the most recently started first."""
    out = []
    for p in folder().glob("*.json"):
        d = read(p.stem)
        if d and d.get("run") == p.stem:
            out.append((d, pid_of(p.stem)))
    return sorted(out, key=lambda x: x[0].get("at", 0), reverse=True)


def state(d, pid):
    """How a watch goes, in a few words."""
    if pid is None:
        return f"ended: {d['why']}" if d.get("why") else "not running"
    if d.get("why"):
        return d["why"]
    return "live" if d.get("ready") else "starting"


def start(d):
    """Starts a watch in the background, with what `d` says, and waits until swint has taken its first batch. Returns
    (pid, what went wrong or None)."""
    record, lock, log = paths(d["run"])
    _write(record, {**d, "at": time.time(), "ready": False, "why": None})
    with open(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
        p = subprocess.Popen(
            [sys.executable, "-u", "-m", "swint.background", d["run"]],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            cwd="/",  # so that nothing in the folder where swint was started can be imported
            start_new_session=True,  # a closed terminal does not end it
        )
    end = time.monotonic() + READY
    while time.monotonic() < end:
        time.sleep(0.2)
        now = read(d["run"]) or {}
        if p.poll() is not None:
            return None, now.get("why") or last_line(log) or "it ended at once"
        if now.get("ready"):
            return p.pid, None
    now = read(d["run"]) or {}
    return p.pid, now.get("why") or "swint hasn't answered yet. Still trying."


def last_line(log):
    try:
        lines = [x for x in log.read_text(errors="replace").splitlines() if x.strip()]
    except OSError:
        return None
    return "".join(c for c in lines[-1] if c.isprintable())[:300] if lines else None


def stop(run, wait=10):
    """Ends a watch and forgets it. Its hooks go first, as it ends; what it was still sending may be cut short after
    `wait` seconds. True if it was running."""
    pid = pid_of(run)
    if pid and pid > 0:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pid = None
        end = time.monotonic() + wait
        while pid and pid_of(run) and time.monotonic() < end:
            time.sleep(0.1)
        if pid and pid_of(run):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            time.sleep(0.2)
    forget(run)
    return bool(pid)
