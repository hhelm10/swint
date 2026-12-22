"""The operator's messages from the console, written into the prompt of a Claude Code session that runs in tmux."""

import json
import os
import shutil
import subprocess
import sys
import time

import pytest

from swint import claude_code

RULE = "\x1b[37m" + "\u2500" * 40 + "\x1b[39m"
SID = "0123abcd-0000-4000-8000-000000000001"


def screen(prompt_row, rule=True):
    """The bottom of Claude Code's screen as `tmux capture-pane -e` gives it."""
    return "\n".join(["some output", RULE if rule else "", prompt_row, RULE if rule else "", "  ? for shortcuts"])


class Tmux:
    """In place of tmux: what it was asked, and what it answers."""

    def __init__(self, shown, mode="0", ok=True):
        self.calls, self.shown, self.mode, self.ok = [], list(shown) if isinstance(shown, list) else [shown], mode, ok

    def __call__(self, *args, text=None):
        self.calls.append((args, text))
        if not self.ok and args[0] != "display-message":
            return None
        if args[0] == "display-message":
            return self.mode + "\n" if "#{pane_in_mode}" in args else "4242\n"
        if args[0] == "capture-pane":
            return self.shown.pop(0) if len(self.shown) > 1 else self.shown[0]
        return ""

    def did(self):
        return [a[0] for a, _ in self.calls if a[0] not in ("display-message", "capture-pane")]


@pytest.mark.parametrize(
    "row, free",
    [
        ("\u276f\u00a0", True),  # empty, as Claude Code draws it when idle
        ("\x1b[2m\u276f\u00a0\x1b[0m", True),  # and while it is at work
        ('\u276f \x1b[2mTry "fix the tests"\x1b[0m', True),  # a suggestion, drawn dimmed
        ("\u276f \x1b[38;2;2;2;2mhalf a sentence\x1b[39m", False),  # a colour of which a part looks like "dim"
        ("\u276f half a sentence", False),  # something the person has not sent
        ("\x1b[2m\u276f\x1b[22m wait", False),
    ],
)
def test_the_prompt_is_free_only_while_empty(monkeypatch, row, free):
    monkeypatch.setattr(claude_code, "_tmux", Tmux(screen(row)))
    assert claude_code.free("%1") is free


def test_nothing_goes_in_while_claude_code_asks_something(monkeypatch):
    asks = "\n".join(
        [
            " Bash command",
            "   rm -rf build",
            " Do you want to proceed?",
            " \u276f 1. Yes",
            "   2. No, and tell Claude what to do differently (esc)",
            "",
            " Esc to cancel",
        ]
    )
    for tmux in (Tmux(asks), Tmux(screen("\u276f "), mode="1"), Tmux(screen("\u276f ", rule=False)), Tmux("")):
        monkeypatch.setattr(claude_code, "_tmux", tmux)
        assert claude_code.paste("%1", "yes") == "waits" and tmux.did() == []


def test_a_paste_is_bracketed_and_sent_with_enter_alone(monkeypatch):
    tmux = Tmux([screen("\u276f "), screen("\u276f [Pasted text #3 +2 lines]")])
    monkeypatch.setattr(claude_code, "_tmux", tmux)
    monkeypatch.setattr(claude_code.time, "sleep", lambda s: None)
    text = "first line\r\nsecond\x1b[201~\x03 line\x7f\n\tthird \u2713"
    assert claude_code.paste("%1", text) == "sent"
    assert tmux.did() == ["load-buffer", "paste-buffer", "send-keys"]
    (load,) = [t for a, t in tmux.calls if a[0] == "load-buffer"]
    # nothing in it can act as a key: neither the end of the bracket nor Ctrl-C
    assert load == "first line\nsecond[201~ line\n\tthird \u2713"
    paste = next(a for a, _ in tmux.calls if a[0] == "paste-buffer")
    assert "-p" in paste and "-d" in paste and paste[-2:] == ("-t", "%1")
    assert [a for a, _ in tmux.calls if a[0] == "send-keys"] == [("send-keys", "-t", "%1", "Enter")]
    assert not any("Escape" in a or "C-c" in a for a, _ in tmux.calls)


@pytest.mark.parametrize(
    "after, text",
    [
        (" Do you want to proceed?\n  1. Yes", "go on"),  # Claude Code began to ask something: Enter would answer it
        (screen("\u276f "), "go on"),  # the text did not arrive
        (screen("\u276f go on and on"), "go on"),  # the person wrote too
        (screen("\u276f [Pasted text #1] and more"), "go on"),
        (screen("\u276f go on"), "go"),
    ],
)
def test_no_enter_unless_the_prompt_holds_the_pasted_text_alone(monkeypatch, after, text):
    tmux = Tmux([screen("\u276f "), after])
    monkeypatch.setattr(claude_code, "_tmux", tmux)
    monkeypatch.setattr(claude_code.time, "sleep", lambda s: None)
    assert claude_code.paste("%1", text) == "unsent" and tmux.did() == ["load-buffer", "paste-buffer"]


@pytest.mark.parametrize(
    "after",
    [
        screen("\u276f go on, \x1b[2m(a hint)\x1b[0m"),
        screen("\u276f [Pasted text #12 +40 lines]"),
        screen("\u276f [Pasted text #2]"),
        "\n".join(["output", RULE, "\u276f go on, a line that", "  wraps onto the next row", RULE, "  hint"]),
    ],
)
def test_enter_when_the_prompt_holds_the_pasted_text_alone(monkeypatch, after):
    tmux = Tmux([screen("\u276f "), after])
    monkeypatch.setattr(claude_code, "_tmux", tmux)
    monkeypatch.setattr(claude_code.time, "sleep", lambda s: None)
    text = "go on, a line that wraps onto the next row" if "wraps" in after else "go on,"
    assert claude_code.paste("%1", text) == "sent" and tmux.did() == ["load-buffer", "paste-buffer", "send-keys"]


def test_tmux_that_takes_no_text_is_an_error(monkeypatch):
    """Nothing reached the session: the only failure that may be tried again."""
    monkeypatch.setattr(claude_code, "_tmux", Tmux(screen("\u276f "), ok=False))
    monkeypatch.setattr(claude_code, "free", lambda pane: True)
    with pytest.raises(OSError):
        claude_code.paste("%1", "go on")


@pytest.mark.parametrize("fails", ["paste-buffer", "send-keys"])
def test_tmux_failing_on_the_paste_or_on_enter_is_unsure(monkeypatch, fails):
    """tmux gives up after 5 seconds (_tmux), but may have pasted, or pressed Enter, before: the text may be there."""
    tmux = Tmux([screen("\u276f "), screen("\u276f go on")])
    real = tmux.__call__

    def call(*args, text=None):
        return None if args[0] == fails else real(*args, text=text)

    monkeypatch.setattr(claude_code, "_tmux", call)
    monkeypatch.setattr(claude_code.time, "sleep", lambda s: None)
    assert claude_code.paste("%1", "go on") == "unsure"


def record(tmp_path, **kw):
    d = tmp_path / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    rec = {"pid": 77, "sessionId": SID, "procStart": "500", "tmux": "work:@3.%9", **kw}
    (d / f"{rec['pid']}.json").write_text(json.dumps(rec))
    return tmp_path


def test_the_pane_must_hold_that_very_claude_code(tmp_path, monkeypatch):
    procs = {77: (60, "500"), 60: (4242, "400"), 4242: (1, "300")}  # Claude Code, a shell, the pane's first process
    monkeypatch.setattr(claude_code, "_stat", lambda pid: procs.get(pid))
    tmux = Tmux("")
    monkeypatch.setattr(claude_code, "_tmux", tmux)
    assert claude_code.pane(SID, record(tmp_path) / "sessions") == "%9"
    assert ("display-message", "-p", "-t", "%9", "#{pane_pid}") in [a for a, _ in tmux.calls]
    for kw in (
        {"procStart": "501"},  # another process has its number now
        {"tmux": None},
        {"tmux": "work"},
        {"tmux": "work:@3.%9; rm x"},
        {"sessionId": "another"},
    ):
        assert claude_code.pane(SID, record(tmp_path / str(len(str(kw))), **kw) / "sessions") is None
    procs[60] = (1, "400")  # tmux's pane holds something else
    assert claude_code.pane(SID, record(tmp_path) / "sessions") is None


@pytest.mark.parametrize("pid", [[77], {"a": 1}, "77", True, 0, -5, 1, None, 7.5])
def test_a_malformed_record_is_passed_over_for_the_next(tmp_path, monkeypatch, pid):
    procs = {77: (60, "500"), 60: (4242, "400"), 4242: (1, "300")}
    monkeypatch.setattr(claude_code, "_stat", lambda p: procs.get(p))  # unhashable values would raise here
    monkeypatch.setattr(claude_code, "_tmux", Tmux(""))
    root = record(tmp_path)
    (root / "sessions" / "0.json").write_text(
        json.dumps({"pid": pid, "sessionId": SID, "procStart": "500", "tmux": "work:@3.%8"})
    )  # read first
    assert claude_code.pane(SID, root / "sessions") == "%9"


# ---------- with tmux itself

APP = r"""
import json, os, sys, termios, tty
out, fd = sys.argv[1], 0
tty.setraw(fd)
pastes = 0


def draw(shown):
    # as Claude Code does: a long or many-lined paste shows as a mark
    os.write(1, ("\x1b[?2004h\x1b[H\x1b[2J" + "\u2500" * 30 + "\r\n\u276f " + shown + "\r\n" + "\u2500" * 30).encode())


draw("")
buf, draft, pasting = b"", b"", False
while True:
    buf += os.read(fd, 65536)
    while buf:
        if buf.startswith(b"\x1b[200~"):
            pasting, buf = True, buf[6:]
        elif buf.startswith(b"\x1b[201~"):
            pasting, buf, pastes = False, buf[6:], pastes + 1
            text = draft.decode()
            draw(f"[Pasted text #{pastes} +{text.count(chr(10))} lines]" if "\n" in text or len(text) > 80 else text)
        elif b"\x1b[201~".startswith(buf[:6]) and len(buf) < 6 or b"\x1b[200~".startswith(buf) and len(buf) < 6:
            break  # the rest of a marker is still on its way
        elif buf[:1] == b"\r" and not pasting:
            with open(out, "a") as f:
                f.write(json.dumps(draft.decode()) + "\n")
            draft, buf = b"", buf[1:]
            draw("")
        else:
            draft, buf = draft + (b"\n" if buf[:1] == b"\r" else buf[:1]), buf[1:]
"""


@pytest.mark.skipif(not shutil.which("tmux") or not os.path.exists("/proc/self/stat"), reason="needs tmux and /proc")
def test_with_tmux_itself(tmp_path, monkeypatch):
    """A program in a pane of a tmux server of its own, in place of Claude Code: it shows the prompt between its rules,
    and notes each line it is sent. Text that is pasted comes as one, with all its lines."""
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))  # a tmux server for this test alone
    monkeypatch.delenv("TMUX", raising=False)
    (tmp_path / "app.py").write_text(APP)
    out = tmp_path / "got"
    tmux = lambda *a: subprocess.run(["tmux", "-f", os.devnull, *a], capture_output=True, text=True, timeout=10)
    assert (
        tmux(
            "new-session", "-d", "-s", "t", "-x", "100", "-y", "30", sys.executable, str(tmp_path / "app.py"), str(out)
        ).returncode
        == 0
    )
    try:
        pane, pid = tmux("display-message", "-p", "-t", "t:", "#{pane_id} #{pane_pid}").stdout.split()
        with open(f"/proc/{pid}/stat") as f:
            began = f.read().rpartition(")")[2].split()[19]
        root = record(tmp_path, pid=int(pid), procStart=began, tmux=f"t:@0.{pane}") / "sessions"
        assert claude_code.pane(SID, root) == pane
        for _ in range(100):
            if claude_code.free(pane):
                break
            time.sleep(0.05)
        text = "one\ntwo  with \u2713\n\nthree " + "long " * 3000
        assert claude_code.paste(pane, text) == "sent"
        assert claude_code.paste(pane, "and again") == "sent"
        for _ in range(100):
            if out.exists() and len(out.read_text().splitlines()) == 2:
                break
            time.sleep(0.05)
        assert [json.loads(x) for x in out.read_text().splitlines()] == [text, "and again"]
    finally:
        tmux("kill-server")
