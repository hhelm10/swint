"""What every harness module must provide, so that `swint watch` needs no exceptions for one of them (harnesses.py)."""

import inspect
import re
from pathlib import Path

import pytest

from swint.commands import CONTROL, WRITE
from swint.harnesses import ALIASES, HARNESSES

each = pytest.mark.parametrize("name", HARNESSES)


def takes(f, *names):
    inspect.signature(f).bind(*[None] * len(names))
    return True


@each
def test_about(name):
    h = HARNESSES[name]
    assert h.TITLE and re.fullmatch(r"[a-z]{2,8}-", h.RUN) and (h.NOTE is None or "\n" not in h.NOTE)
    assert h.CAPTURES and set(h.CAPTURES) <= {"metadata", "redacted", "full"} and set(h.TAKES) <= {*WRITE, *CONTROL}


@each
def test_reading(name):
    h = HARNESSES[name]
    assert (
        isinstance(h.place(), Path)
        and takes(h.sessions)
        and takes(h.find, "query", "paths")
        and takes(h.title, "path")
        and takes(h.session_of, "path")
        and takes(h.done, "path")
    )
    wanted = dict.fromkeys(
        ("follow", "offsets", "swarm", "swarm_name", *(("seen", "allows", "watch_key") if h.TAKES else ()))
    )
    inspect.signature(h.sync).bind("path", "transport", "capture", "role", **wanted)


@each
def test_writing(name):
    h = HARNESSES[name]
    if not h.TAKES:
        return
    assert takes(h.add_hooks, "session", "allow", "folder") and takes(h.remove_hooks, "session", "folder")
    # any line may come
    for line in ({}, {"type": "user"}, {"type": "user", "message": None}, {"type": None, "payload": []}):
        assert h.given(line) is None and not h.typed(line)


@each
def test_ids_are_safe_as_names_of_folders(name):
    for bad in ("..", "/tmp/..", "a/../..", "", "x y", "-", "\n"):
        # there the id is the name of a folder above
        path = Path(bad) / "a" / "b" / "c" if name == "antigravity" else Path(bad)
        with pytest.raises(ValueError):
            HARNESSES[name].session_of(path)


def test_names():
    assert (
        len({h.RUN for h in HARNESSES.values()}) == len(HARNESSES)
        and set(ALIASES.values()) <= set(HARNESSES)
        and not set(ALIASES) & set(HARNESSES)
    )
