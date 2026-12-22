"""`swint` and `swint -t TYPE -wx SESSION -s SWARM`: finds the session and its swarm, says what is allowed, and starts a
watch in the background (watches.py), or here with --foreground. Without a session, at a terminal, it asks for both."""

import argparse
import contextlib
import json
import os
import re
import signal
import sys
import time
import urllib.error

from . import commands, control, menu, tools, watches
from .client import clean, settings, ulid
from .hook import can_lock
from .connect import first_login, transport
from .harnesses import ALIASES, HARNESSES
from .offsets import Offsets
from .redact import redact

SWARM_ID = r"[A-Za-z0-9._:@-]{1,128}"
SAYS = {
    "message": "send messages (the agent gets them as if you had typed them; they approve nothing)",
    "connect": "connect it with other agents of its swarm, which can then write to it (marked as from that agent; they "
    "approve nothing)",
    "pause": "pause it",
    "resume": "resume it",
    "stop": "stop it",
}
LEVELS = (
    ("read", ()),
    ("read and message", tuple(control.WRITE)),
    ("read, message, pause and stop", (*control.WRITE, *control.CONTROL)),
)


# what ends a watch from outside; Windows has no SIGHUP
HANGUPS = tuple(getattr(signal, n) for n in ("SIGTERM", "SIGHUP") if hasattr(signal, n))


class Over(KeyboardInterrupt):
    """The operator ended this watch in the console, or deleted its session. Like Ctrl-C, it ends the watch with what it allowed."""


class Watching:
    """The transport of one watch: each batch says which watch it is, so that the operator can end this one. The first
    batch that swint takes calls `ready`."""

    def __init__(self, t, ready=None):
        self.t, self.watch, self.ready, self.over, self.deleted = t, ulid(), ready, False, False

    @property
    def url(self):
        return self.t.url

    @property
    def key(self):  # for where a batch that is set aside was going
        return self.t.key

    @property
    def failed(self):
        return self.t.failed

    def ask(self, path, body):
        return self.t.ask(path, body)

    def quietly(self, body):
        """For the thread that takes commands: it notes the end, and the watch itself ends at its next batch."""
        r = self.t.send({**body, "watch": self.watch})
        if isinstance(r, dict) and r.get("over"):
            self.over, self.deleted = True, bool(r.get("deleted"))
        return r

    def send(self, body):
        if self.over:
            raise Over
        r = self.quietly(body)
        if r is not None and self.ready:
            ready, self.ready = self.ready, None
            ready()
        if self.over:
            raise Over
        return r


def called(harness, path):
    return "".join(ch for ch in harness.title(path) or "(unnamed)" if ch.isprintable())[:80]  # names are untrusted text


def show(harness, paths, limit=20):
    for p in paths[:limit]:
        name = called(harness, p)
        active = time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(getattr(harness, "active", lambda p: p.stat().st_mtime)(p))
        )
        print(f"  {getattr(harness, 'short', lambda id: id[:8])(harness.session_of(p))}  {active}  {name}")


def show_all(every):
    """The sessions of each harness, and where it looked if it found none: another folder may be set in that program's
    own shell."""
    for k, paths in every.items():
        show(HARNESSES[k], paths)
    for k, paths in every.items():
        if not paths:
            print(f"  none of {HARNESSES[k].TITLE}, looked in {HARNESSES[k].place()}")


def swarm(text):
    text = text.strip()
    if not text.isprintable() or not 1 <= len(text) <= 200:
        raise argparse.ArgumentTypeError("the name or id of a swarm, 1-200 characters")
    return text


def find_swarm(t, text, retry=15):
    """(id, name) of the swarm that a person calls `text`. The name is only given for one that has none yet. Ends the
    program rather than guess."""
    text = redact(text)  # as in the batches that follow, so that the same name is found again
    while True:
        try:
            said = t.ask("/v1/swarms/find", {"name": text})
            break
        except urllib.error.HTTPError as e:
            if e.code in (404, 405) and re.fullmatch(SWARM_ID, text):  # an older server, which only knows ids
                return text, None
            if e.code != 429 and e.code < 500:
                sys.exit(
                    "This swint server can't look up a swarm by name yet. Give its id."
                    if e.code in (404, 405)
                    else "This machine's key no longer works. Run `swint` to connect it again."
                    if e.code == 401
                    else f"swint couldn't look up the swarm (HTTP {e.code})."
                )
            why = f"swint answered HTTP {e.code}"
        except OSError as e:
            why = f"swint is unreachable ({type(getattr(e, 'reason', e)).__name__})"
        print(f"{why}; retrying in {retry}s", file=sys.stderr)
        time.sleep(retry)
    return chosen(text, said)


def chosen(text, said):
    """What to do with swint's answer about a swarm."""
    ids, new, taken = said.get("ids") or [], said.get("new"), said.get("taken")
    if not all(re.fullmatch(SWARM_ID, x) for x in (*ids, *filter(None, (new, taken)))):
        sys.exit("swint's answer about the swarm was not understood")
    if len(ids) > 1:
        sys.exit(
            f"{len(ids)} swarms are called {text}. Give the id of the one you mean:\n"
            + "\n".join(f"  -s {x}" for x in ids)
        )
    if ids:
        # what swint calls it, so that it is shown by its name and not by an id or address that was given
        name = said.get("name") if len(ids) == 1 else None
        name = menu.plain(name, 200) if isinstance(name, str) and name.strip() else None
        return ids[0], name or (text if ids[0] != text else None)
    if taken:
        sys.exit(
            f"No swarm is called {text}, and its id would be {taken}, which another swarm already has. Use "
            f"`-s {taken}` for that swarm, or choose another name."
        )
    if not new:
        sys.exit("No swarm has that name, and no id can be made from it. Give both: -s ID --swarm-name NAME")
    print(f"New swarm: {text}" + (f" (id {new})" if new != text else "") + ".")
    return new, text if new != text else None


def agent_type(text):
    t = ALIASES.get(text, text)
    if t not in HARNESSES:
        raise argparse.ArgumentTypeError(f"must be {', '.join(HARNESSES)}")
    return t


def operations(text):
    """`--allow`: single operations by name. Nothing here stands for "everything"."""
    ops = [x.strip() for x in text.split(",")]
    for x in ops:
        if x not in (*control.WRITE, *control.CONTROL):
            raise argparse.ArgumentTypeError(
                f"that cannot be allowed; possible are {', '.join((*control.WRITE, *control.CONTROL))}"
            )
    return ops


def same_key(pin):
    """Asks the person at this machine, once for each project."""
    print(
        f"The console signs what it sends with this control key:\n  {pin}\nCompare it with the one your console or "
        "its operator shows. A wrong key would let somebody else write to this session."
    )
    try:
        return input("Is it the same? Type yes: ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def unavailable(e):
    """Why the console can't be given what was asked for, from what went wrong."""
    if isinstance(e, urllib.error.HTTPError):
        return (
            "This machine's key can only send what the agent does; it can't take messages for it. Run `swint login` "
            "to connect this machine in your browser, or use -r to only read."
            if e.code in (401, 403)
            else f"swint answered HTTP {e.code}"
        )
    if isinstance(e, KeyError):
        return "swint's answer about its control key was not understood"
    return str(e)


def trusted(pins, ask=True):
    """The console's control key, agreed to once on this machine: for a machine that was connected in the browser, by
    that click; else asked here. Ends the program if it can't be had."""
    try:
        return control.trust(pins, same_key if ask and sys.stdin.isatty() else None, control.get)
    except (urllib.error.HTTPError, KeyError, commands.Unsupported, OSError, ValueError) as e:
        sys.exit(f"Not watching. The console can't be given what you asked for: {unavailable(e)}")


def take_commands(h, session, allow, pins, send, capture="redacted"):
    """Starts listening for one session and adds its hooks. Raises ValueError with the reason if a permission that was
    asked for cannot be had."""
    listener = None
    try:
        c = control.trust(pins, None, control.get)
        listener = control.listen(session, send, {**c, "allow": allow}, fetch=control.get, capture=capture, harness=h)
        h.add_hooks(session, allow, control.FOLDER)
        return listener, c["pins"]
    except (urllib.error.HTTPError, KeyError, commands.Unsupported, OSError, ValueError) as e:
        if listener:
            listener.close()
        raise ValueError(f"The console can't be given what was asked for: {unavailable(e)}") from None


class Shown:
    """In place of a Transport: prints each batch as it would be sent."""

    failed = ()

    def send(self, body):
        # ASCII only, so nothing in it can reach the terminal as a command
        print(json.dumps(clean(body), default=str, indent=1))
        return {}


def dry_run(h, path, a, allow):
    """What a watch would send of a session so far. It keeps no note of it, so that a real one afterwards starts at the
    beginning."""
    if allow:
        sys.exit("--dry-run only shows what would be sent. Leave out -w, -x and --allow.")
    if not h.TAKES and "redacted" not in h.CAPTURES:
        sys.exit(f"--dry-run doesn't work for {h.TITLE} yet.")
    if a.swarm and not a.swarm_name:
        print("The swarm is shown as you typed it; a real watch looks up its id.", file=sys.stderr)
    print(
        f"Dry run: what would be sent of {called(h, path)} with --capture {a.capture}. Nothing is sent.",
        file=sys.stderr,
    )
    h.sync(
        path,
        Shown(),
        a.capture,
        a.role,
        follow=True,
        once=True,
        swarm=a.swarm,
        swarm_name=a.swarm_name,
        log=lambda line: None,
    )


def refused(t, e):
    """Why swint took nothing more, where the person can do something about it."""
    code = t.failed[-1][0] if t.failed else None
    if code == 401:
        return (
            "This machine's key no longer works: it was removed, or replaced by another login. Run `swint` to connect "
            "again."
        )
    if code == 404:
        return "This session was sent before from another machine or with another key, so this one can't add to it."
    return str(e)


def age(seconds):
    if seconds < 120:
        return "active now"
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= n:
            return f"{int(seconds // n)}{unit} ago"
    return "active now"


def active(h, p):
    try:
        return getattr(h, "active", lambda p: p.stat().st_mtime)(p)
    except OSError:
        return 0


def pick(a):
    """(type of agent, path) of the one session that the person named. None if they named none: then all are listed."""
    kinds = [a.type] if a.type else list(HARNESSES)
    every = {k: HARNESSES[k].sessions() for k in kinds}
    if not a.session:
        print("Sessions on this machine. Watch one with `swint SESSION_NAME`, or run `swint` in a terminal to choose:")
        return show_all(every)
    found = [(k, p) for k in kinds for p in HARNESSES[k].find(a.session, every[k])]
    if len(found) != 1:
        print(f"{len(found)} sessions match that name or id" + (":" if found else "; the most recent are:"))
        if not found:
            show_all(every)
        for k in kinds:
            show(HARNESSES[k], [p for x, p in found if x == k])
        if len({k for k, _ in found}) > 1:
            print(f"Say which agent you mean with -t: {', '.join(sorted({k for k, _ in found}))}")
        sys.exit(1)
    return found[0]


def given(a):
    """Whether the line said what the console may do."""
    return bool(a.read or a.write or a.control or a.allow)


def default_level():
    """What the console may do where nobody said: read and message, for a machine that a person connected in the
    browser. A key made by hand only reads, unless it is told more."""
    return 1 if (settings()[1] or "").startswith("swint_m") else 0


def permitted(a, h, path, level=None):
    """(what the console may do, what was asked for and this harness does not take)"""
    if given(a):
        asked = {*(control.WRITE if a.write else ()), *(control.CONTROL if a.control else ())}
    else:
        asked = set(LEVELS[default_level() if level is None else level][1])
    # -w and -x give what the harness takes; --allow asks for exactly that
    left = asked - set(h.TAKES) if h.TAKES else set()
    allow = {*(asked - left), *(x for L in a.allow for x in L)}
    if not given(a) and not h.TAKES:
        return set(), set()
    if allow and not h.TAKES:
        sys.exit(f"{called(h, path)} can only be read for now. Leave out -w, -x and --allow.")
    if allow - set(h.TAKES):
        sys.exit(
            f"{h.TITLE} doesn't support this yet: {', '.join(sorted(allow - set(h.TAKES)))}. It supports: "
            f"{', '.join(h.TAKES)}"
        )
    return allow, left


def can_say(allow):
    """What the console may do, in a few words."""
    allow = set(allow)
    for words, ops in reversed(LEVELS):
        if allow == set(ops):
            return words
    return ", ".join(["read", *(x for x in SAYS if x in allow)])


def tell(h, path, a, url, allow, left, listener, pins, foreground=True):
    """Says what begins now, and what the console can do to the session."""
    session = h.session_of(path)
    print(f"Watching {called(h, path)} ({session[:8]}) with --capture {a.capture}, sending to {url}")
    if h.NOTE:
        print(h.NOTE)
    print("The console can: " + ", ".join(["read", *(SAYS[x] for x in SAYS if x in allow)]))
    if left:
        print(getattr(h, "CANNOT", f"{h.TITLE} doesn't support this yet: {', '.join(sorted(left))}"))
    if allow:
        print(
            f"Trusting control key {', '.join(p.rsplit(':', 1)[-1][:16] + '…' for p in pins)} until the watch "
            "ends. The agent keeps running after that."
        )
        if listener.links:
            print(
                "This watch signs what the session writes to other agents. Compare this key with the console's "
                f"when you connect it: {listener.links.key.shown}"
            )
        if allow & set(control.WRITE):
            print(
                getattr(listener, "arrives", None)
                or getattr(h, "ARRIVES", "Messages arrive from the next prompt in that session on.")
            )
        if allow & set(control.CONTROL) and hasattr(h, "HOLDS"):
            print(h.HOLDS.format(session=session))
        if "pause" in allow and "resume" not in allow:
            print(f"The console can't resume it. After a pause, run `swint resume {session[:8]}` here.")
        s = control.in_force(session)
        if s in allow:
            print(f"A {s} from an earlier watch applies again. Lift it with `swint resume {session[:8]}`.")
    if foreground:
        print("Ctrl-C stops watching; the agent keeps running.")


def follow(h, path, a, t, retry, offsets, allow, listener, note=lambda **k: None):
    """Streams the session until it ends, however often swint cannot be reached. What the harness notes besides the
    transcript (claude_code.held) is held over the retries."""
    keep = getattr(h, "held", None)
    with keep(os.path.splitext(os.path.basename(path))[0], a.capture) if keep else contextlib.nullcontext() as kept:
        return _follow(h, path, a, t, retry, offsets, allow, listener, note, kept)


def _follow(h, path, a, t, retry, offsets, allow, listener, note, kept):
    said = None
    while True:
        also = {} if kept is None else {"held": kept}
        if listener:
            key = listener.links and listener.links.key.text
            also.update(seen=listener.saw, allows=allow, watch_key=key)
        try:
            return h.sync(
                path,
                t,
                a.capture,
                a.role,
                follow=True,
                offsets=offsets,
                swarm=a.swarm,
                swarm_name=a.swarm_name,
                **also,
            )
        except ConnectionError as e:
            if str(e) != said:  # once, and not every few seconds while swint is away
                print(
                    f"{e}; retrying every {retry}s (what the session does meanwhile is sent when swint is back, "
                    "if this watch is still running then)",
                    file=sys.stderr,
                )
                said = str(e)
                note(why=f"{e}. Still trying.")
            time.sleep(retry)
        except RuntimeError as e:
            raise Failed(refused(t, e)) from None


class Failed(Exception):
    """Why a watch ended, as the person reads it."""


def let_go(h, kind, session, listener):
    """Takes our hooks out of the harness's settings, and ends the listening."""
    try:
        h.remove_hooks(session, control.FOLDER)
    except (OSError, ValueError) as e:
        print(
            f"Couldn't remove the hooks from {h.TITLE}'s settings ({e}). They do nothing while swint isn't "
            f"watching. `swint uninstall {kind}` removes them.",
            file=sys.stderr,
        )
    listener.close()


def job(a, kind, path, allow):
    """What a watch needs to know, also when it starts again after a restart. Names are untrusted text."""
    h = HARNESSES[kind]
    return {
        "run": h.RUN + h.session_of(path),
        "kind": kind,
        "session": h.session_of(path),
        "name": called(h, path),
        "swarm": a.swarm,
        "swarm_name": a.swarm_name,
        "swarm_shown": menu.plain(a.swarm_name or a.swarm or "", 80),
        "allow": sorted(allow),
        "capture": a.capture,
        "role": a.role,
    }


def run_job(d, foreground, retry=15):
    """The watch itself: streams the session that `d` names, takes commands if it allows any, and ends with all of it.
    In the background it notes how it goes in its record. Raises Failed with the reason if it can't go on."""
    h, kind = HARNESSES[d["kind"]], d["kind"]
    found = [p for p in h.sessions() if h.session_of(p) == d["session"]]
    if not found:
        raise Failed("The session is no longer on this machine.")
    path, session, allow = found[0], d["session"], set(d["allow"])
    a = argparse.Namespace(
        capture=d["capture"], role=d["role"], swarm=d["swarm"], swarm_name=d["swarm_name"], session=session
    )
    note = (lambda **k: None) if foreground else (lambda **k: watches.note(d["run"], **k))

    def ready():
        note(ready=True, why=None)
        noticed()

    t = Watching(transport(), ready=ready)
    listener, pins, old, noted = None, (), {}, False

    def end(*_):
        raise KeyboardInterrupt

    try:
        # so that the hooks go also when the terminal is closed, or `swint stop` ends it
        old = {s: signal.signal(s, end) for s in HANGUPS}
        if allow:
            listener, pins = take_commands(h, session, allow, (), t.quietly, a.capture)
            if listener.links:
                note(key=listener.links.key.shown)
        elif getattr(h, "WAITS", False) and can_lock():  # only the hooks that note that the session waits
            try:
                h.add_hooks(session, set(), control.FOLDER)
                noted = True
            except (OSError, ValueError) as e:
                print(f"Can't tell swint when the agent waits for you: {e}", file=sys.stderr)
        tell(h, path, a, t.url, allow, set(), listener, pins, foreground)
        follow(h, path, a, t, retry, Offsets(), allow, listener, note)
    except Over:
        print(
            "This session was deleted in the console, so its watch ended. The agent keeps running."
            if t.deleted
            else "The operator ended this watch in the console."
        )
        if not foreground:
            watches.forget(d["run"])
        return "over"
    except KeyboardInterrupt:
        print("Stopped watching.")
    except ValueError as e:
        raise Failed(str(e)) from None
    finally:
        for s in old:
            signal.signal(s, signal.SIG_IGN)  # a second signal must not end this before the hooks are gone
        if listener:
            let_go(h, kind, session, listener)
        elif noted:
            try:
                h.remove_hooks(session, control.FOLDER)
            except (OSError, ValueError):
                pass  # they do nothing once the watch is gone, and the next watch takes them out
        h.done(path)
        for s, was in old.items():
            signal.signal(s, was)


def connected():
    """Makes sure this machine is connected, also when its key was removed in the console. Gives the swarms that it can
    join, or None where swint can't list them."""
    if not all(settings()[:2]):
        first_login()
    try:
        return control.get("/v1/swarms/mine")["swarms"]
    except urllib.error.HTTPError as e:
        if e.code != 401:
            return None
        if os.environ.get("SWINT_API_KEY"):
            sys.exit("The key in SWINT_API_KEY no longer works.")
        print("This machine's key no longer works: it was removed in the console, or replaced.")
        first_login(again=True)
        try:
            return control.get("/v1/swarms/mine")["swarms"]
        except (urllib.error.HTTPError, OSError, ValueError, KeyError, TypeError):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def choose_swarm(t, offered):
    """(id, name) of the swarm that the person picks, or makes. `offered` comes from swint, and is untrusted."""
    rows = [
        (x["id"], menu.plain(x.get("name") or x["id"]))
        for x in offered or []
        if isinstance(x, dict) and isinstance(x.get("id"), str) and re.fullmatch(SWARM_ID, x["id"])
    ]
    chosen = menu.Menu("Swarm", [*rows, (None, "New swarm")]).pick() if rows else None
    if chosen:
        return chosen, None
    # None: swint could not list them, as for a key made by hand. A name it knows joins that swarm
    ask = "Name of the swarm to join, or of a new one: " if offered is None else "Name of the new swarm: "
    while True:
        try:
            name = input(ask).strip()
        except EOFError:
            sys.exit("No swarm chosen. Nothing was started.")
        if name and name.isprintable() and len(name) <= 200:
            return find_swarm(t, name)


def sessions_here(kinds, most=40):
    """(kind, path, when it was last active) of the sessions on this machine, the most recently active first."""
    rows = []
    for k in kinds:
        h = HARNESSES[k]
        try:
            rows += [(k, p, active(h, p)) for p in h.sessions()[:most]]
        except (OSError, ValueError):
            continue
    return sorted(rows, key=lambda r: r[2], reverse=True)[:most]


def choose_sessions(kinds, swarm_shown, level):
    """The sessions that the person picks, and what the console may do with them."""
    found = sessions_here(kinds)
    if not found:
        sys.exit(
            "No agent sessions on this machine. "
            + "; ".join(f"{HARNESSES[k].TITLE}: looked in {HARNESSES[k].place()}" for k in kinds)
        )
    running = {d["run"]: d for d, pid in watches.every() if pid}
    now, rows = time.time(), []
    for k, p, at in found:
        h = HARNESSES[k]
        d = running.get(h.RUN + h.session_of(p))
        name = called(h, p)
        where = f" · watched in {d['swarm_shown']}" if d and d.get("swarm_shown") else " · watched" if d else ""
        rows.append(((k, p), f"{name:<24}  {h.TITLE:<15}  {age(now - at)}{where}"))
    level = [level]

    def change(m):
        level[0] = (level[0] + 1) % len(LEVELS)
        m.note = f"The console can: {LEVELS[level[0]][0]}"

    m = menu.Menu(
        f"Agents to add to {swarm_shown}", rows, many=True, extra={"p": ("p to change what the console can do", change)}
    )
    m.note = f"The console can: {LEVELS[level[0]][0]}"
    return m.pick(), level[0]


CODE = re.compile(r"[2-9a-hjkmnp-z]{4}-[2-9a-hjkmnp-z]{4}")


def console_link(swarm):
    """The swarm's page: by its address, which says nothing of its name. Where swint can't say it, by its id, which
    leads there too."""
    from . import login

    if not swarm:
        return None
    try:
        console = login.console_of(settings()[0])
    except (login.Failed, TypeError):
        return None
    try:
        code = next((x.get("code") for x in control.get("/v1/swarms/mine")["swarms"] if x.get("id") == swarm), None)
    except (urllib.error.HTTPError, OSError, ValueError, KeyError, TypeError, AttributeError):
        code = None
    return f"{console}/s/{code}" if isinstance(code, str) and CODE.fullmatch(code) else f"{console}/swarms/{swarm}"


DONE, TODO = "✓", "○"


def step(mark, text):
    """One item of the list that ends a start: done, or for the person to do."""
    print(f"{mark} " + text.replace("\n", "\n  "))


def started(d, why, todo=(), done=()):
    """The watch that was started, and what the person still has to do for it."""
    if why and not watches.pid_of(d["run"]):
        print(f"✗ {d['name']}: {why}")
        return False
    where = f" is in {d['swarm_shown']}" if d.get("swarm_shown") else " is watched"
    can = f"The console can: {can_say(d['allow'])}"
    if why:  # it runs, and has not been heard from yet
        place = f" in {d['swarm_shown']}" if d.get("swarm_shown") else ""
        step(TODO, f"{d['name']}{place} ({can_say(d['allow'])}): {why.rstrip('.')}. `swint ls` shows when it's live")
    else:
        step(DONE, f"{d['name']}{where}. {can}")
    for line in done:
        step(DONE, line)
    for line in todo:
        step(TODO, line)
    return True


def in_background(d):
    """Starts the watch that `d` names, in place of one that runs already for the same session."""
    if watches.pid_of(d["run"]):
        watches.stop(d["run"])
    pid, why = watches.start(d)
    h = HARNESSES[d["kind"]]
    todo = []
    if set(d["allow"]) & set(control.CONTROL) and hasattr(h, "TODO"):
        todo = [x.format(session=d["session"]) for x in h.TODO]
    done = []
    if "connect" in d["allow"]:
        done, more = tools.steps(d["kind"], d["session"])
        restarts = any("resume" in x for x in todo)  # Codex's own steps say to start it again already
        todo += [x for x in more if not (restarts and "after a restart" in x)]
    return started(d, why, todo, done)


def finish(swarm, n):
    if not n:
        sys.exit(1)
    link = console_link(swarm)
    if link:
        step(DONE, f"View the swarm in the console:\n{link}")
    step(DONE, "Running in the background. `swint ls` lists your swarms and agents.")
    step(DONE, "`swint stop` stops watching. `swint disconnect` disconnects this machine.")


def resume_offer():
    """Watches that ran when this machine stopped, or that died: started again if the person wants that. True if they
    did."""
    gone = [d for d, pid in watches.every() if not pid]
    if not gone:
        return False
    print("These were watched until this machine restarted, or the watch ended:")
    for d in gone:
        print(f"  {d['name']}" + (f" in {d['swarm_shown']}" if d.get("swarm_shown") else ""))
    try:
        again = input("Watch them again? [Y/n] ").strip().lower() in ("", "y", "yes")
    except EOFError:
        again = False
    if not again:
        for d in gone:
            forget_one(d)
        return False
    n = sum(in_background({k: d[k] for k in d if k not in ("at", "ready", "why", "key")}) for d in gone)
    finish(gone[0].get("swarm"), n)
    return True


def forget_one(d):
    """Forgets a watch that does not run, with anything that it may have left in the harness's settings."""
    h = HARNESSES.get(d.get("kind"))
    if h and h.TAKES and d.get("allow"):
        try:
            h.remove_hooks(d["session"], control.FOLDER)
        except (OSError, ValueError):
            pass
    watches.forget(d["run"])


def guided(a):
    """`swint` at a terminal: connects if needed, then asks for the swarm and the agents."""
    kinds = [a.type] if a.type else list(HARNESSES)
    offered = connected()
    if resume_offer():
        return
    t = transport()
    try:
        if a.swarm:
            a.swarm, a.swarm_name = find_swarm(t, a.swarm)
        else:
            a.swarm, a.swarm_name = choose_swarm(t, offered)
            if a.swarm_name is None:
                a.swarm_name = next((x.get("name") for x in offered or [] if x.get("id") == a.swarm), None)
        shown = menu.plain(a.swarm_name or a.swarm, 80)
        # as `swint SESSION` would: read and message where the machine was connected in the browser, else read
        chosen, level = choose_sessions(kinds, shown, default_level() if not given(a) else 0)
    except KeyboardInterrupt:
        sys.exit("\nNothing was started.")
    if given(a):
        level = None
    jobs, capture = [], a.capture
    for kind, path in chosen:
        h = HARNESSES[kind]
        allow, _ = permitted(a, h, path, level)
        a.capture = capture if capture in h.CAPTURES else h.CAPTURES[0]
        jobs.append(job(a, kind, path, allow))
    if any(d["allow"] for d in jobs):
        trusted(a.control_key)
    finish(a.swarm, sum(in_background(d) for d in jobs))


NOTICE = (
    "Before your first watch: swint sends the whole session from its beginning, with its subagents. By default that "
    "means prompts, replies, tool calls and their results, with the secrets it recognizes masked; it can miss some. "
    "-r limits what the console can do, not what is sent; --capture metadata sends lengths instead of text. Stopping "
    "a watch deletes nothing. Read more: https://github.com/hhelm10/swint/blob/main/SECURITY.md\n"
)


def _told():
    return watches.FOLDER.parent / "told"


def notice():
    """Said on each machine before a watch starts, until one has started (`noticed`)."""
    if not _told().exists():
        print(NOTICE)


def noticed():
    """A watch has started: the notice is not said again. Where that can't be noted, it is said again next time."""
    try:
        _told().parent.mkdir(parents=True, exist_ok=True)
        _told().write_text("")
    except OSError:
        pass


def cmd_watch(a, retry=15):
    if not a.dry_run:
        notice()
    if not a.session and not a.dry_run and menu.interactive():
        return guided(a)
    named = pick(a)
    if not named:
        return
    kind, path = named
    h = HARNESSES[kind]
    if a.capture not in (None, *h.CAPTURES):
        sys.exit(f"{called(h, path)} is only ever sent with --capture {' or '.join(h.CAPTURES)}")
    a.capture = a.capture or h.CAPTURES[0]
    if a.dry_run:
        return dry_run(h, path, a, permitted(a, h, path, 0)[0] if given(a) else set())
    if not all(settings()[:2]):
        first_login()
    allow, left = permitted(a, h, path)
    t = transport()
    if a.swarm and not a.swarm_name:  # with --swarm-name too, -s is an id
        try:
            a.swarm, a.swarm_name = find_swarm(t, a.swarm, retry)
        except KeyboardInterrupt:
            sys.exit("\nNot watching.")
    elif a.swarm and not re.fullmatch(SWARM_ID, a.swarm):
        sys.exit("with --swarm-name, -s is the swarm's id: letters, digits and ._:@-")
    if allow:
        trusted(a.control_key)
    d = job(a, kind, path, allow)
    if a.foreground or os.name != "posix":
        return here(d, left, retry)
    if left:
        print(getattr(h, "CANNOT", f"{h.TITLE} doesn't support this yet: {', '.join(sorted(left))}"))
    finish(a.swarm, in_background(d))


def here(d, left, retry):
    """A watch in this terminal, until Ctrl-C. `swint ls` shows it too."""
    held = None
    try:
        held = watches.Held(d["run"])
        from .commands import _write

        _write(watches.paths(d["run"])[0], {**d, "at": time.time(), "ready": False, "why": None, "here": True})
    except ValueError as e:
        sys.exit(str(e))
    except (OSError, ImportError):  # no lock where there is no fcntl, as on Windows: then `swint ls` doesn't show it
        pass
    if left:
        print(getattr(HARNESSES[d["kind"]], "CANNOT", f"doesn't support this yet: {', '.join(sorted(left))}"))
    try:
        run_job(d, True, retry)
    except Failed as e:
        sys.exit(str(e))
    finally:
        if held:
            watches.forget(d["run"])
            held.close()
