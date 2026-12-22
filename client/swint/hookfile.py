"""Our hooks in a settings file that belongs to somebody else: Claude Code's settings.json, or another harness's file
with the same layout, {"hooks": {EVENT: [{"hooks": [HOOK]}]}}. Everything else in the file stays as it is.

Every hook of ours runs `python hook.py WHAT FOLDER SESSION`. In it, "args" holds these words, or where the harness
knows no "args", "command" holds all of them in one shell line."""

import json
import os
import shlex
import shutil
from contextlib import contextmanager
from pathlib import Path

from .commands import CONTROL, WRITE
from .hook import allowed, watching

HOOK = str(Path(__file__).with_name("hook.py"))


def _words(hook):
    if not isinstance(hook, dict):
        return []
    if isinstance(hook.get("args"), list):
        return [str(a) for a in hook["args"]]
    try:
        return shlex.split(hook.get("command") or "")
    except (ValueError, TypeError, AttributeError):  # somebody else's, in a shell language of its own
        return []


def ours(hook, session=None):
    words = _words(hook)
    return any(w.endswith(os.path.join("swint", "hook.py")) for w in words) and (
        session is None or words[-1] == session
    )


def _running(folder, session):
    """Whether a watch runs beside this session: one that reads it, or one that may do something."""
    return watching(str(folder / session)) or any(allowed(str(folder / session), op) for op in (*WRITE, *CONTROL))


def set_hooks(file, wanted, folder, session=None):
    """Put `wanted` (event -> hook) into a settings file in place of our hooks for `session`, and of those whose watch
    is gone; with no session, in place of all of ours. `folder` is where the watches keep their sessions."""
    _locked(
        file,
        wanted,
        folder,
        lambda h: ours(h) and (session is None or ours(h, session) or not _running(folder, _words(h)[-1])),
    )


def share_hook(file, event, hook, folder):
    """One hook for all sessions. If it is there already it stays where it is: Codex remembers what a person trusts by
    its text and its place."""
    _locked(file, {event: hook}, folder, lambda h: ours(h) and h != hook)


def unshare_hooks(file, folder, used):
    """Takes such a hook out again, unless `used()` says that another watch needs it."""
    _locked(file, {}, folder, lambda h: ours(h) and not used())


def named_hooks(file, hooks, folder, used=lambda: False):
    """The same for a file with the layout {NAME: {EVENT: ...}}, as Antigravity has it: ours are all under the name
    "swint". Without
    `hooks` they go, unless `used()` says that another watch needs them."""
    with _alone(folder):
        file, old, d = _read(file)
        if not isinstance(d, dict):
            raise ValueError(f"{file} does not look like a file with hooks; nothing was changed")
        if d.get("swint") == hooks or not hooks and used():
            return
        clean = d.pop("swint", None) is None
        # the copy is of the file as it was without us, so ours in an older form must not get into it
        _save(file, old, {**d, "swint": hooks} if hooks else d, keep=clean)


@contextmanager
def _alone(folder):
    try:
        import fcntl
    except ImportError:
        raise OSError("this system can't lock files as swint needs") from None

    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(folder / "settings.lock", "a") as lock:  # two watches may start or end at the same moment
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _locked(file, wanted, folder, drop):
    with _alone(folder):
        _set_hooks(file, wanted, drop)


def _read(file):
    """The file that it really is, its text (None: there is none) and what is in it."""
    file = Path(os.path.realpath(file))
    try:
        old = file.read_text(encoding="utf-8")
        return file, old, json.loads(old)
    except FileNotFoundError:
        return file, None, {}
    except ValueError:
        raise ValueError(f"{file} is not valid JSON; nothing was changed") from None


def _save(file, old, d, keep):
    """Writes it, and with `keep` first a copy of the file as it was."""
    file.parent.mkdir(parents=True, exist_ok=True)
    if old is not None and keep:
        _replace(file.with_name(file.name + ".before-swint"), old, file)
    _replace(file, json.dumps(d, indent=2, ensure_ascii=False) + "\n", file if old is not None else None)


def _set_hooks(file, wanted, drop):
    file, old, d = _read(file)
    hooks = d.get("hooks", {}) if isinstance(d, dict) else None
    if not isinstance(hooks, dict) or not all(
        isinstance(g, list) and all(isinstance(x, dict) and isinstance(x.get("hooks", []), list) for x in g)
        for g in hooks.values()
    ):
        raise ValueError(f"{file} does not look like a settings file with hooks; nothing was changed")
    clean = not any(ours(h) for L in hooks.values() for g in L for h in g.get("hooks", []))
    for event in list(hooks):
        groups = []
        for g in hooks[event]:
            kept = [h for h in g.get("hooks", []) if not drop(h)]
            if kept or not g.get("hooks"):
                groups.append({**g, "hooks": kept} if "hooks" in g else g)
        if groups or not hooks[event]:
            hooks[event] = groups
        else:
            del hooks[event]
    for event, hook in wanted.items():
        if not any(hook in g.get("hooks", []) for g in hooks.get(event, [])):
            hooks.setdefault(event, []).append({"hooks": [hook]})
    if hooks:
        d["hooks"] = hooks
    else:
        d.pop("hooks", None)
    if old is None and not d:
        return
    _save(file, old, d, keep=clean)  # the copy is of the file as it was without us


def _replace(file, text, like=None):
    """Write a file in one step. Settings may hold secrets, so nobody else can read it at any moment, unless the file it
    is `like` allows that."""
    tmp = file.with_name(f".{file.name}.{os.getpid()}")
    tmp.unlink(missing_ok=True)
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    if like:
        shutil.copymode(like, tmp)
    os.replace(tmp, file)
