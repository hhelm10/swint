"""Single keys from the person at a terminal, and copying a text to their clipboard. Standard library only.

Every key that is read here may also be left unpressed: where a terminal can't give single keys, `keys()` has nobody to
listen to."""

import base64
import contextlib
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time

try:
    import termios
    import tty
except ImportError:  # Windows
    termios = None


def over_ssh():
    return bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"))


# ---------- keys


class Keys:
    """`read(seconds)` gives the keys pressed in that time, as soon as there are any."""

    def __init__(self, fd=None):
        self.fd = fd

    def __bool__(self):
        return self.fd is not None

    def read(self, seconds):
        if not self:
            time.sleep(seconds)
            return ""
        if not select.select([self.fd], [], [], seconds)[0]:
            return ""
        got = os.read(self.fd, 64)
        if not got:  # the terminal is gone
            self.fd = None
        # an arrow key is no letter, nor Enter: what keys like it send is left out, and what was typed with them stays
        return re.sub(rb"\x1b(\[[0-?]*[ -/]*[@-~]|O.|.)?", b"", got).decode("ascii", "ignore")


@contextlib.contextmanager
def keys():
    """Keys count without Enter, and aren't shown, until this ends. However it ends, also by a signal, the terminal is
    as it was before."""
    try:
        fd = sys.stdin.fileno()
        before = termios.tcgetattr(fd) if termios and threading.current_thread() is threading.main_thread() else None
    except (AttributeError, ValueError, OSError, termios.error if termios else OSError):
        before = None
    if before is None:
        yield Keys()
        return

    def back():
        # and drops keys that nobody read, or the shell would get them
        termios.tcsetattr(fd, termios.TCSAFLUSH, before)

    def end(number, _):
        raise SystemExit(128 + number)

    def rest(number, _):  # Ctrl-Z, and later `fg`
        back()
        signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)
        signal.signal(number, rest)
        tty.setcbreak(fd)

    old = {}
    try:
        for number, does in ((signal.SIGTERM, end), (signal.SIGHUP, end), (signal.SIGTSTP, rest)):
            old[number] = signal.signal(number, does)
        tty.setcbreak(fd)  # Ctrl-C still works
        yield Keys(fd)
    finally:
        with contextlib.suppress(termios.error):  # the terminal may be closed by now
            back()
        for number, does in old.items():
            signal.signal(number, does)


# ---------- the clipboard


def _run(command, text):
    """Whether this program took the text. It gets it on its standard input: in a command line, others could read it."""
    if not shutil.which(command[0]):
        return False
    try:
        return (
            subprocess.run(
                command, input=text.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def _programs():
    """What can copy here. Over SSH these would fill the clipboard of the wrong machine."""
    if over_ssh():
        return
    if sys.platform == "darwin":
        yield ["pbcopy"]
    if os.environ.get("WSL_DISTRO_NAME"):
        yield ["clip.exe"]
    if os.environ.get("WAYLAND_DISPLAY"):
        yield ["wl-copy"]
    if os.environ.get("DISPLAY"):
        yield ["xclip", "-selection", "clipboard"]


def _through_the_terminal(text):
    """Asks the terminal itself (OSC 52), which is on the person's own machine also over SSH. It never answers, so
    nobody knows whether it did it."""
    if os.environ.get("TERM", "dumb") in ("dumb", "linux") or not sys.stdout.isatty():
        return False
    # from 3.2 on it passes it to the terminal around it
    if os.environ.get("TMUX") and _run(["tmux", "load-buffer", "-w", "-"], text):
        return True
    ask = f"\x1b]52;c;{base64.b64encode(text.encode()).decode()}\x07"
    if os.environ.get("TMUX"):
        ask = "\x1bPtmux;" + ask.replace("\x1b", "\x1b\x1b") + "\x1b\\"
    elif os.environ.get("STY"):  # GNU screen
        ask = f"\x1bP{ask}\x1b\\"
    sys.stdout.write(ask)
    sys.stdout.flush()
    return True


def copy(text):
    """Copies it, and says what is known about that."""
    if any(_run(p, text) for p in _programs()):
        return "Copied"
    return (
        "Sent to your clipboard" if _through_the_terminal(text) else "This terminal can't copy: select the link above"
    )
