"""Single keys while a link waits, and copying it: in a real terminal (a pty), with a made-up swint."""

import base64
import fcntl
import os
import re
import select
import signal
import sys
import textwrap
import time

import pytest

pty, termios = pytest.importorskip("pty"), pytest.importorskip("termios")

from swint import terminal  # noqa: E402

LINK = re.compile(r"https://themarc\.ai/console/connect#[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}\.[A-Za-z0-9_-]{22}")
# `swint login` as it is, but for swint's answers: waiting, until a file says what else
PROGRAM = textwrap.dedent("""
    import json, sys, time, webbrowser
    from pathlib import Path
    from swint import cli, login
    home, links, make = Path(sys.argv[1]), [], login.Attempt.link
    login.EVERY = .2
    login.Attempt.link = lambda a, console: links.append(a) or make(a, console)
    webbrowser.open = lambda link: not (home / "opened").open("a").write(link + "\\n") or True
    def call(url, path, body, key=None, ca=None):
        if path == "/v1/connect":
            return {"expires_in": 300}
        says = (home / "says").read_text() if (home / "says").exists() else "waiting"
        if says == "gone":
            (home / "says").unlink()
        if says == "broken":
            raise RuntimeError("a mistake in swint")
        if says != "connected":
            return {"state": says}
        a, said = links[-1], json.dumps({"v": 1, "account": "ada@example.com", "project": "p-1", "pins": []}).encode()
        return {
            "state": says,
            "said": login.b64u(said),
            "proof": login.proof(a.k, "swint-connect-v1 page", a.code, a.prefix, a.sha256, said),
            "by": {"account": "ada@example.com", "project": "p-1"},
        }
    login.call = call
    cli.main(["login"])
""")


class Terminal:
    def __init__(self, home, env, bin=()):
        (home / "bin").mkdir()
        for name, text in dict(bin).items():
            (home / "bin" / name).write_text("#!/bin/sh\n" + text)
            (home / "bin" / name).chmod(0o755)
        (home / "login.py").write_text(PROGRAM)
        self.home, self.text, self.read_to = home, "", 0
        self.master, self.slave = pty.openpty()
        self.before = termios.tcgetattr(self.slave)
        self.pid = os.fork()
        if not self.pid:
            os.setsid()
            # a suite started in the background ignores Ctrl-C, and so would this terminal's program, which a person starts
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            for fd in (0, 1, 2):
                os.dup2(self.slave, fd)
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
            path = os.path.dirname(os.path.dirname(os.path.abspath(terminal.__file__)))
            os.execve(
                sys.executable,
                [sys.executable, str(home / "login.py"), str(home)],
                {
                    "HOME": str(home),
                    "PATH": f"{home / 'bin'}:/usr/bin:/bin",
                    "TERM": "xterm-256color",
                    "PYTHONPATH": path,
                    "PYTHONDONTWRITEBYTECODE": "1",
                    **env,
                },
            )

    def until(self, text, seconds=15):
        """Reads on until this comes, after what was waited for before."""
        end, seen = time.monotonic() + seconds, len(self.text)
        while text not in self.text[self.read_to :]:
            assert time.monotonic() < end, f"{text!r} did not come: {self.text[seen:]!r}"
            if select.select([self.master], [], [], 0.2)[0]:
                self.text += os.read(self.master, 4096).decode()
        self.read_to = self.text.index(text, self.read_to) + len(text)

    def press(self, key):
        os.write(self.master, key.encode())

    def ended(self):
        _, status = os.waitpid(self.pid, 0)
        assert termios.tcgetattr(self.slave) == self.before  # as it was, however it ended
        return status

    def says(self, what):
        (self.home / "says").write_text(what)


@pytest.fixture
def start(tmp_path):
    made = []

    def make(bin=(), **env):
        made.append(Terminal(tmp_path, env, bin))
        return made[-1]

    yield make
    for t in made:
        try:
            os.kill(t.pid, signal.SIGKILL)
            os.waitpid(t.pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass
        os.close(t.master)
        os.close(t.slave)


def test_with_a_browser(start, tmp_path):
    t = start(DISPLAY=":0", bin={"xclip": f'echo "$@" > {tmp_path}/how; cat > {tmp_path}/copied'})
    t.until("the link works for 5 minutes")
    link = LINK.search(t.text)[0]
    assert (
        f"\r\n{link}\r\n" in t.text
        and "Press Enter to open it, or c to copy it." in t.text
        and not (tmp_path / "opened").exists()  # only when the person asks for it
    )
    t.press("\n")
    t.until("Opening it in your browser")
    assert (tmp_path / "opened").read_text() == link + "\n"
    t.press("\x1b[C\x1bOM")  # an arrow key, and Enter of the number pad, count for nothing
    t.press("c")
    t.until("Copied")
    # not on the command line
    assert (tmp_path / "copied").read_text() == link and (tmp_path / "how").read_text() == "-selection clipboard\n"
    assert set((tmp_path / "opened").read_text().split()) == {link}
    t.says("connected")
    t.until("Connected as ada@example.com")
    assert t.ended() == 0 and "\x1b" not in t.text


def test_over_ssh(start, tmp_path):
    t = start(DISPLAY=":0", SSH_CONNECTION="1 2 3 4", bin={"xclip": f"cat > {tmp_path}/wrong"})
    t.until("the link works for 5 minutes")
    assert "Press Enter" not in t.text and "Press c to copy it." in t.text
    t.press("\nC")
    t.until("Sent to your clipboard")
    (asked,) = re.findall("\x1b]52;c;([^\x07]*)\x07", t.text)
    assert base64.b64decode(asked).decode() == LINK.search(t.text)[0]
    # neither clipboard nor browser of that machine
    assert not (tmp_path / "wrong").exists() and not (tmp_path / "opened").exists()


def test_a_link_that_ran_out(start):
    t = start(SSH_CONNECTION="1 2 3 4")
    t.until("the link works for 5 minutes")
    t.says("gone")
    t.until("Run swint to get a new one.")
    assert t.ended() != 0 and len(LINK.findall(t.text)) == 1 and termios.tcgetattr(t.slave) == t.before


@pytest.mark.parametrize("how", ["ctrl-c", "broken", "term", "hangup"])
def test_the_terminal_is_as_it_was_however_it_ends(start, how):
    t = start()
    t.until("the link works for 5 minutes")
    time.sleep(0.3)
    assert termios.tcgetattr(t.slave) != t.before
    if how == "ctrl-c":
        t.press("\x03")
        t.until("Nothing was connected")
    elif how == "broken":
        t.says("broken")
        t.until("a mistake in swint")
    else:
        os.kill(t.pid, signal.SIGTERM if how == "term" else signal.SIGHUP)
    assert t.ended() != 0 and not (t.home / ".config" / "swint" / "config.json").exists()


@pytest.mark.parametrize(
    "env, bin, said, wrote",
    [
        # the program is there and fails
        ({"DISPLAY": ":0"}, {"xclip": "exit 1"}, "Sent to your clipboard", "\x1b]52;c;aGk=\x07"),
        ({"WAYLAND_DISPLAY": "w"}, {"wl-copy": "cat > /dev/null"}, "Copied", ""),
        ({"WSL_DISTRO_NAME": "u"}, {"clip.exe": "cat > /dev/null"}, "Copied", ""),
        ({"TMUX": "x"}, {"tmux": "exit 1"}, "Sent to your clipboard", "\x1bPtmux;\x1b\x1b]52;c;aGk=\x07\x1b\\"),
        ({"TMUX": "x"}, {"tmux": "cat > /dev/null"}, "Sent to your clipboard", ""),
        ({"STY": "x"}, {}, "Sent to your clipboard", "\x1bP\x1b]52;c;aGk=\x07\x1b\\"),
        ({"TERM": "dumb"}, {}, "This terminal can't copy: select the link above", ""),
    ],
)
def test_ways_to_copy(tmp_path, monkeypatch, capsys, env, bin, said, wrote):
    for v in ("DISPLAY", "WAYLAND_DISPLAY", "WSL_DISTRO_NAME", "TMUX", "STY", "SSH_CONNECTION", "SSH_TTY"):
        monkeypatch.delenv(v, raising=False)
    for k, v in {"TERM": "xterm", "PATH": f"{tmp_path}:/bin", **env}.items():
        monkeypatch.setenv(k, v)
    for name, text in bin.items():
        (tmp_path / name).write_text("#!/bin/sh\n" + text)
        (tmp_path / name).chmod(0o755)
    monkeypatch.setattr(terminal.sys, "platform", "linux")
    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    assert terminal.copy("hi") == said and capsys.readouterr().out == wrote


def test_without_a_terminal_nobody_listens(monkeypatch):
    with terminal.keys() as keys:
        assert not keys and keys.read(0) == ""
