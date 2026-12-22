"""What hook.py reads of the watch beside a session: its lock file, once for each look, and checked."""

import builtins
import fcntl
import json

import pytest

from swint import hook


def locked(folder, content):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "watch.lock").write_text(content if isinstance(content, str) else json.dumps(content))
    f = open(folder / "watch.lock")
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return f


def test_no_watch_no_snapshot(tmp_path):
    assert hook.watch(str(tmp_path)) is None
    (tmp_path / "watch.lock").write_text(json.dumps({"allow": ["message"]}))
    assert hook.watch(str(tmp_path)) is None  # written, but nobody holds it
    assert hook.may_tell(str(tmp_path)) == [] and not hook.allowed(str(tmp_path), "message")


@pytest.mark.parametrize("content", ["{", "[]", '"x"', {"allow": "message"}, {"allow": [1]}, {"run": "r"}])
def test_a_malformed_lock_is_no_watch(tmp_path, content):
    f = locked(tmp_path, content)
    assert hook.watch(str(tmp_path)) is None and hook.may_tell(str(tmp_path)) == [] and hook.pasted(str(tmp_path)) == []
    f.close()


def test_what_a_snapshot_gives(tmp_path):
    f = locked(tmp_path, {"allow": ["message", "connect", "stop"], "pushes": ["message"]})
    w = hook.watch(str(tmp_path))
    assert hook.may_tell(str(tmp_path), w) == ["message", "agent-message"] and hook.pasted(str(tmp_path), w) == [
        "message"
    ]
    assert hook.allowed(str(tmp_path), "stop", w) and not hook.allowed(str(tmp_path), "pause", w)
    f.close()
    f = locked(tmp_path, {"allow": ["message"], "pushes": True})  # the harness takes messages itself
    assert hook.may_tell(str(tmp_path)) == []
    f.close()


def test_wait_reads_the_lock_once_for_each_look(tmp_path, monkeypatch):
    f = locked(tmp_path, {"allow": ["message"], "pushes": ["message"]})
    (tmp_path / "new").mkdir()
    opened, looks, real = [], [], builtins.open

    def counting(file, *a, **k):
        if str(file).endswith("watch.lock"):
            opened.append(file)
        return real(file, *a, **k)

    def sleep(s):
        looks.append(len(opened))
        if len(looks) == 3:
            f.close()  # the watch ends: the next look finds nothing to give

    monkeypatch.setattr(builtins, "open", counting)
    monkeypatch.setattr(hook.time, "sleep", sleep)
    monkeypatch.setattr(hook, "_note", lambda *a, **k: None)
    assert hook.wait(str(tmp_path)) is None
    assert looks == [1, 2, 3] and len(opened) == 4
