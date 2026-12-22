"""A queue that an older version wrote, read by this one: what an older watch and its hook left half way through a long
message, or before any of it was given. The older version runs in a process of its own, from its own source: set
SWINT_OLD to the client folder of an older checkout (a git worktree at 0.1.0.dev3, d46e670)."""

import json
import os
import subprocess
import sys
import time

import pytest

from swint import claude_code, control
from test_control import OP, SID, Api, given, here, listener, statuses, tmux, told  # noqa: F401 (here: a fixture)

OLD = os.environ.get("SWINT_OLD")
pytestmark = pytest.mark.skipif(not OLD, reason="needs an older version's client folder: SWINT_OLD")

WRITE = r"""
import json, os, sys, time
from pathlib import Path
root, give, see, route = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
text = (root / "text").read_text()
from swint import claude_code, control
control.FOLDER, control.SETUP = root / "control", root / "control.json"
os.environ["CLAUDE_CONFIG_DIR"] = str(root / "claude")
if route == "hook":  # outside tmux: its hook gives the operator's messages
    claude_code.pane = lambda session: None
else:  # in tmux, where the prompt was never free: after a minute its hook gives it
    claude_code.pane = lambda session: "%9"
    claude_code.paste = lambda pane, text: "waits"
import test_control as t
api = t.Api()
w = t.listener(api)
api.command("message", args={"text": text})
w.tick()
if route == "fallback":
    for m in w.sent.values():
        m["at"] -= control.FREE + 1
    w.tick()
gave = []
for _ in range(give):
    gave.append(t.given())
    w.tick()
for i, g in enumerate(gave[:see]):
    w.saw(t.told(g, uuid=f"0ld0000{i}-2222-4333-8444-555555555555"))
    w.tick()
w.alive.close()  # killed: then upgraded
print(json.dumps({"gave": gave}))
"""


def older(root, text, give, see, route="hook"):
    """What the older version's watch and hook did with `text`: `give` parts given, `see` of them in the transcript."""
    (root / "text").write_text(text)
    env = {**os.environ, "PYTHONPATH": f"{OLD}{os.pathsep}{os.path.join(OLD, 'tests')}", "HOME": str(root)}
    env.pop("TMUX", None)
    r = subprocess.run(
        [sys.executable, "-c", WRITE, str(root), str(give), str(see), route],
        env=env,
        cwd=root,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1])["gave"]


def body(g):
    return g.removeprefix(OP)


TEXTS = {"even": "\U0001f600" * 50_000, "uneven": "\U0001f600" * 44_480 + "\n" + "\U0001f603" * 5_519}


def upgraded(monkeypatch, restart):
    pasted = tmux(monkeypatch, "sent") if restart == "tmux" else []
    if restart == "no tmux":
        monkeypatch.setattr(claude_code, "pane", lambda session: None)
    api = Api()
    api.n = 1  # the older watch had the command
    return api, listener(api), pasted


@pytest.mark.parametrize("route", ["hook", "fallback"])
@pytest.mark.parametrize("text", TEXTS)
@pytest.mark.parametrize("first_seen", ["before", "after"])
@pytest.mark.parametrize("restart", ["tmux", "no tmux"])
def test_half_given_by_an_older_version(here, monkeypatch, route, text, first_seen, restart):  # noqa: F811
    """The older hook gave the start, split as that version splits. This one gives exactly the rest, by the hook, as
    that version split it: the bodies join to the text, nothing is pasted, and it is delivered once."""
    text = TEXTS[text]
    (first,) = older(here, text, 1, 1 if first_seen == "before" else 0, route)
    api, w, pasted = upgraded(monkeypatch, restart)
    w.tick()
    w.tick()
    if first_seen == "after":
        w.saw(told(first, uuid="0ld00010-2222-4333-8444-555555555555"))  # its line, read by this version
    assert pasted == []
    rest = []
    while list((control.FOLDER / SID / "new").glob("*.json")):
        assert len(rest) < 3
        rest.append(given())
        w.saw(told(rest[-1], uuid=f"0ld0002{len(rest)}-2222-4333-8444-555555555555"))
        w.tick()
    assert body(first) + "".join(body(g) for g in rest) == text and pasted == []
    w._overdue(time.time() + 2 * control.HANDED)
    w.tick()
    assert statuses(api) == ["delivered"]


@pytest.mark.parametrize("both", [True, False])
def test_queued_by_an_older_version_and_not_given(here, monkeypatch, both):  # noqa: F811
    """Queued by the older watch, which split it into one part; nothing given before the upgrade. This version splits
    it as it does now, the parts join to the text exactly, and only all of them deliver it."""
    text = "\U0001f600" * 44_990
    older(here, text, 0, 0)
    api, w, _ = upgraded(monkeypatch, "no tmux")
    w.tick()
    got = []
    while list((control.FOLDER / SID / "new").glob("*.json")):
        assert len(got) < 4
        got.append(given())
    assert len(got) == 2 and "".join(body(g) for g in got) == text
    for i, g in enumerate(got):
        if both or i == 1:
            w.saw(told(g, uuid=f"0ld0003{i}-2222-4333-8444-555555555555"))
    w.tick()
    w._overdue(time.time() + 2 * control.HANDED)
    w.tick()
    assert statuses(api) == (["delivered"] if both else ["undelivered"])
