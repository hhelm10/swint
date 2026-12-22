"""Choosing from a list in the terminal: arrow keys and Enter, and Space to choose several. Standard library only.

Where the terminal can't give single keys, the rows are numbered and the person types numbers instead. Every row is
untrusted text, so only printable characters of it are shown."""

import os
import shutil
import sys
import unicodedata

from . import terminal

SHOWN = 10  # rows at a time; the list scrolls


def plain(text, most=60):
    """Printable, on one line, and cut to `most` columns."""
    out, width = [], 0
    for ch in "".join(c for c in str(text) if c.isprintable()):
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if width + w > most:
            out.append("…")
            break
        out.append(ch)
        width += w
    return "".join(out)


def presses(got):
    """The keys in what the terminal gave at once: names for the few that count, and letters."""
    named = {
        b"\x1b[A": "up",
        b"\x1bOA": "up",
        b"\x1b[B": "down",
        b"\x1bOB": "down",
        b"\r": "enter",
        b"\n": "enter",
        b" ": "space",
        b"\x03": "ctrl-c",
    }
    out, i = [], 0
    while i < len(got):
        for seq, name in named.items():
            if got.startswith(seq, i):
                out.append(name)
                i += len(seq)
                break
        else:
            if got[i : i + 1] == b"\x1b":  # another sequence, such as a key that means nothing here
                j = i + 1
                if got[j : j + 1] in (b"[", b"O"):
                    j += 1
                    while j < len(got) and not 0x40 <= got[j] <= 0x7E:
                        j += 1
                    j += 1
                out.append("escape" if j == i + 1 else None)
                i = j
            else:
                ch = got[i : i + 1].decode("ascii", "ignore")
                out.append(ch.lower() if ch.isprintable() else None)
                i += 1
    return [x for x in out if x]


def interactive():
    return sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM", "dumb") != "dumb"


class Menu:
    """`rows`: (key, text). `pick()` gives the key of the chosen row, or with `many` the keys of those chosen. `extra`:
    {letter: (label, does)}, where `does(menu)` may change the footer; it is shown below the list."""

    def __init__(self, title, rows, many=False, extra=None, note=None, out=None):
        self.title, self.rows, self.many, self.extra, self.note = title, list(rows), many, extra or {}, note
        self.at, self.top, self.chosen, self.drawn, self.out = 0, 0, set(), 0, out or sys.stdout

    def lines(self, width):
        out = [self.title]
        end = min(len(self.rows), self.top + SHOWN)
        if self.top:
            out.append("  ↑ more")
        for i in range(self.top, end):
            mark = ("[x] " if i in self.chosen else "[ ] ") if self.many else ""
            out.append(f"{'>' if i == self.at else ' '} {mark}{plain(self.rows[i][1], width - 8)}")
        if end < len(self.rows):
            out.append("  ↓ more")
        keys = "space to choose several, enter to add" if self.many else "enter to choose"
        out.append(plain(", ".join([keys, *(label for label, _ in self.extra.values())]), width - 1))
        if self.note:
            out.append(plain(self.note, width - 1))
        return out

    def draw(self):
        width = shutil.get_terminal_size((80, 24)).columns
        if self.drawn:
            self.out.write(f"\x1b[{self.drawn}A\r\x1b[J")
        lines = self.lines(width)
        self.out.write("\n".join(lines) + "\n")
        self.out.flush()
        self.drawn = len(lines)

    def clear(self):
        if self.drawn:
            self.out.write(f"\x1b[{self.drawn}A\r\x1b[J")
            self.out.flush()
            self.drawn = 0

    def move(self, by):
        self.at = (self.at + by) % len(self.rows)
        if self.at < self.top:
            self.top = self.at
        elif self.at >= self.top + SHOWN:
            self.top = self.at - SHOWN + 1

    def pick(self):
        if not self.rows:
            raise ValueError("nothing to choose from")
        if not interactive():
            return self.numbered()
        with terminal.keys() as keys:
            if not keys:
                return self.numbered()
            self.out.write("\x1b[?25l")  # no cursor while choosing
            try:
                self.draw()
                while True:
                    got = os.read(keys.fd, 64)
                    if not got:
                        raise EOFError
                    for key in presses(got):
                        if key in ("ctrl-c", "escape", "q"):
                            raise KeyboardInterrupt
                        if key in ("up", "k"):
                            self.move(-1)
                        elif key in ("down", "j"):
                            self.move(1)
                        elif key == "space" and self.many:
                            self.chosen ^= {self.at}
                        elif key == "enter":
                            self.clear()
                            if self.many:
                                return [self.rows[i][0] for i in sorted(self.chosen or {self.at})]
                            return self.rows[self.at][0]
                        elif key in self.extra:
                            self.extra[key][1](self)
                    self.draw()
            finally:
                self.out.write("\x1b[?25h")
                self.out.flush()

    def numbered(self):
        """Where no single key can be read: the rows with numbers, and the person types one, or several with `many`."""
        print(self.title)
        for i, (_, text) in enumerate(self.rows, 1):
            print(f"  {i}. {plain(text)}")
        for letter, (label, does) in self.extra.items():
            print(f"  {letter}: {label}")
        if self.note:
            print(self.note)
        while True:
            said = input("Numbers, separated by spaces: " if self.many else "Number: ").strip().lower()
            if said in self.extra:
                self.extra[said][1](self)
                if self.note:
                    print(self.note)
                continue
            try:
                n = [int(x) for x in said.replace(",", " ").split()] or [1]
            except ValueError:
                continue
            if all(1 <= x <= len(self.rows) for x in n) and (self.many or len(n) == 1):
                keys = [self.rows[x - 1][0] for x in dict.fromkeys(n)]
                return keys if self.many else keys[0]
