"""Taking commands from an operator (PROTOCOL.md, section 5; docs/harnesses.md). `swint watch` with a permission
listens for one session, checks each command, and leaves what it accepted in local files for the hooks (hook.py), which
the harness's module adds to its settings and takes out again when it ends."""

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from . import claude_code, links
from .client import CONFIG, answer, check_url, opener, retry_after, settings, ulid
from .commands import (
    CONTROL,
    FROM_AGENT,
    PAIRED,
    STATE_OPS,
    WRITE,
    Inbox,
    Rejected,
    _write,
    framed,
    parse_public,
    pin_of,
    given_pieces,
    pieces,
    trusted_keys,
    verify,
)
from .redact import shape


def shown_name(name):
    """An agent's name as a note shows it: one line, quoted, so that it can be copied into a command."""
    return json.dumps(" ".join(str(name).split())[:200], ensure_ascii=False)


def connected_note(x):
    """What a session is told when a person connects it with another agent."""
    name = shown_name(x["name"])
    how = (
        "both ways"
        if x["in"] and x["out"]
        else "you can write to it, it can't write to you"
        if x["out"]
        else "it can write to you, you can't write to it"
    )
    write = (
        f' Write to it with the swint tool send_message if you have it, else run: swint send {name} "your message"'
        if x["out"]
        else ""
    )
    return f"swint: you are now connected with the agent {name} ({how}).{write}"


SETUP = CONFIG.with_name("control.json")
FOLDER = Path(os.environ.get("SWINT_STATE", Path.home() / ".local" / "state" / "swint")) / "control"
DAY = 24 * 3600
UNHELD = "The session's hook didn't answer. Someone at the machine has to open the session again and trust the hook."
WAITS = "Someone at the session interrupted it. The message arrives once they write there again."
PASTED = (
    "The session runs in tmux, so messages from the console arrive in its prompt as if you had typed them, once "
    "nothing is written or asked there. One that finds the prompt busy for a minute arrives through a hook instead, as "
    "a hook's output. Messages from other agents always arrive through a hook."
)
HOOKED = (
    "Messages arrive through a hook from the next prompt in that session on. {title} shows them as a hook's output, "
    "not as your prompt. Where swint can tell which tmux pane a session runs in (on Linux, which shows processes in "
    "/proc), messages from the console arrive in its prompt as your own words instead."
)
UNSURE = {
    "unsent": "it may stand unsent in the prompt in tmux, as something else stood there just before Enter",
    "unsure": "tmux failed while pasting it or pressing Enter, so it may stand in the prompt, or may have been sent",
    "restart": "the watch ended while it was being pasted, so it may stand in the prompt in tmux, or have been sent",
}
RECONCILE = ". swint won't send it again: send it there with Enter, or delete it."


def flat(text):
    """The words of a text with one space between each two."""
    return " ".join(text.split())


# why swint says a connection ended, as the session is told. Nothing goes along it any more; a person can connect anew
ENDED = {
    "removed": "was removed",
    "expired": "has ended",
    "revoked": "has ended: the key it was signed with was revoked",
    "rejected": "has ended: a watch refused it",
    "restarted": "has ended because a watch was started again",
}
HANDED = 3600  # seconds after its end that a message which was handed over may still show up
FREE = 60  # seconds that a message for the prompt in tmux waits for it to be free, before the hook gives it


def get(path, **params):
    url, key, ca = settings()
    req = urllib.request.Request(
        f"{check_url(url)}{path}?{urllib.parse.urlencode(params)}", headers={"Authorization": f"Bearer {key}"}
    )
    with opener(ca).open(req, timeout=10) as r:
        return answer(r)


def post(path, body):
    url, key, ca = settings()
    req = urllib.request.Request(
        f"{check_url(url)}{path}",
        json.dumps(body).encode(),
        {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    with opener(ca).open(req, timeout=10) as r:
        return answer(r)


# ---------- which key to believe


def _pins():
    """project -> pins that the person at this machine agreed to."""
    try:
        d = json.loads(SETUP.read_text())
    except FileNotFoundError:
        return {}
    return d["projects"] if "projects" in d else {d["project"]: d["pins"]}  # the older form, with one project


def pin(project, pins):
    """From now on these keys count for this project, and no others."""
    SETUP.parent.mkdir(parents=True, exist_ok=True)
    _write(SETUP, {"projects": {**_pins(), project: sorted(pins)}})


def trust(given=(), ask=None, fetch=get):
    """Whose commands count: {"project", "pins"}. A pin is agreed to once, by the person at this machine, who compares
    it with what the console shows (`ask(pin)` says whether it is the same). After that another key is refused and not
    asked about: whoever took over the API could offer one."""
    if os.name != "posix":
        raise ValueError("Taking commands works on Linux and macOS only.")
    # a trial with zeros: raises Unsupported if ML-DSA cannot be checked on this machine
    verify("ml-dsa-65", bytes(1952), b"", bytes(3309))
    d = fetch("/v1/control-keys")
    project, offered, known = d["project"], [k["public"] for k in d["keys"]], _pins()
    pins = sorted(given) or known.get(project)
    if pins:
        if not trusted_keys(pins, offered):
            raise ValueError(
                "No control key of this project matches that pin. Compare it with the one the console shows."
                if given
                else "swint offers a different control key from the one accepted on this machine. Ask your operator "
                "whether it was replaced; if so, pass the new one with --control-key."
            )
    else:
        new = sorted({pin_of(parse_public(k)) for k in offered})
        if len(new) != 1:
            raise ValueError(
                "This project has no control key yet."
                if not new
                else "This project has several control keys. Pass the right one with --control-key."
            )
        if not ask:
            raise ValueError(
                "No one is here to confirm the console's control key. Compare it with the one the console shows "
                f"and pass it: --control-key {new[0]}"
            )
        if not ask(new[0]):
            raise ValueError("Not confirmed. Nothing was allowed.")
        pins = new
    if known.get(project) != pins:
        pin(project, pins)
    return {"project": project, "pins": pins}


# ---------- while watching


def resume_here(session):
    """Lift a stop or pause from this machine. True if there was one."""
    folder = FOLDER / session
    try:
        s = json.loads((folder / "state.json").read_text())
    except FileNotFoundError:
        return False
    _write(folder / "state.json", {**s, "op": "resume", "by": "someone at the machine"})
    return s["op"] != "resume"


def in_force(session):
    """ "stop" or "pause" if one was given to this session and not lifted, or None."""
    try:
        op = json.loads((FOLDER / session / "state.json").read_text())["op"]
    except (OSError, ValueError, KeyError):
        return None
    return op if op in ("stop", "pause") else None


UPGRADED = (
    "The first part may have reached the session. The upgrade of swint stopped the rest. Check the transcript before "
    "sending it again."
)


class Listener:
    """Fetches commands for one session, stores the good ones for the hooks, and reports what became of each."""

    def __init__(
        self,
        session,
        send,
        c,
        fetch=get,
        say=lambda m: print(m, file=sys.stderr),
        post=post,
        capture="redacted",
        harness=claude_code,
    ):
        """`c` is what trust() gave, and `allow`. One at a time for a session: it holds a lock, and what it allows ends
        with it."""
        self.harness, self.session, self.pushes = harness, session, hasattr(harness, "push")
        # the operator's messages go into the prompt where a harness can do that, as the person's own words
        self.pane = harness.pane(session) if hasattr(harness, "pane") and "message" in c["allow"] else None
        self.arrives = (
            (PASTED if self.pane else HOOKED).format(title=harness.TITLE) if hasattr(harness, "pane") else None
        )
        self.pushing, self.rests, self.failed = threading.Lock(), False, False  # `rests`: see harnesses.py
        self.run, self.folder, self.pins = harness.RUN + session, FOLDER / session, c["pins"]
        self.fetch, self.send, self.say = fetch, send, say
        FOLDER.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.folder.mkdir(exist_ok=True, mode=0o700)
        self._hold(c["allow"])
        self.box = Inbox(self.folder, {}, c["project"], self.run, c["allow"])
        self.links = links.Links(self.run, c["project"], self.folder) if "connect" in c["allow"] else None
        self._tell_links()
        self.out, self.read_to, self.capture = self.links and links.Outgoing(self.folder, self.links, post), 0, capture
        # `saw` comes from the thread that reads the transcript
        self.after, self.receipts, self.over, self.lock = 0, [], [], threading.RLock()
        (self.folder / "sent").mkdir(exist_ok=True, mode=0o700)
        self.sent = {f.stem: json.loads(f.read_text()) for f in (self.folder / "sent").glob("*.json")}
        self.claimed, self.early = self._claims(), {}
        for id, m in list(self.sent.items()):
            self.claimed.update({u: {"at": m["at"], "id": id} for u in m.get("lines", ())})
            if "final" in m:  # decided before a restart, and perhaps sent: the same receipt again, never another
                self._done(id, *m["final"])
        (self.folder / "pasting").mkdir(exist_ok=True, mode=0o700)
        for id, m in self.sent.items():
            m.setdefault("left", [m.get("text")])  # written by an earlier version
        # a paste that an earlier watch began: its command is out of the hooks' sight, and stays so. One that it knew
        # was sent only lost its file there; any other may stand in the prompt, and is never given again
        for f in (self.folder / "pasting").glob("*.json"):
            m = self.sent.get(f.stem)
            if m and m["handed"] and not m.get("trying"):
                f.unlink(missing_ok=True)
            elif m:
                self._unsure(f.stem, m, m.get("unsure") or "restart")
            else:
                f.unlink(missing_ok=True)  # it was answered already
        for id, m in self.sent.items():
            if m.get("trying") and not m["handed"]:  # begun, before its command was moved
                self._unsure(id, m, "restart")
        self._route()
        self._settle()

    def _route(self):
        """A watch that starts in tmux, or outside it where an earlier one was in it, gives what still waits as it
        gives a new message now: pasted, or by the hook with the label's parts. Not one that was handed, begun, or of
        which it is unsure what came: those are never given again. One that an older version noted without the number
        of its parts (0.1.0.dev3) gets all of them as take() splits them now, if none was given; if one was, those that
        version's split leaves (commands._legacy), or, where they don't agree with what it noted, a final undelivered
        (UPGRADED)."""
        if self.pushes:
            return
        for id, m in list(self.sent.items()):
            try:
                c = json.loads((self.folder / "new" / f"{id}.json").read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(c, dict) or c.get("op") not in ("message", FROM_AGENT) or "parts" in m:
                continue  # noted by this version
            if c.get("part") and c.get("split") != "now":  # 0.1.0.dev3 gave its start: the rest as it split it
                old = [p.strip() for p in pieces(c)]
                seen = len(old) - len(m["left"])
                if m.get("paste") or m["handed"] or not 0 <= seen <= c["part"] or m["left"] != old[seen:]:
                    self._done(id, "undelivered", UPGRADED)
                    continue
                m.update(parts=len(old), split="legacy")  # its own first part stays, for the line it may still show
            elif c.get("part"):  # this version's hook gave a part before this ran: as it splits now, from the start
                m.update(left=[p.strip() for p in given_pieces(c)], begun=False)
                m["parts"] = len(m["left"])
            elif not m.get("paste") and not m["handed"]:  # 0.1.0.dev3's, nothing given yet: split as now
                m.update(left=[p.strip() for p in given_pieces(c)], begun=False)
                m["parts"] = len(m["left"])
            else:
                continue
            _write(self.folder / "sent" / f"{id}.json", m)
        for id, m in self.sent.items():
            if m["handed"] or m.get("trying") or m.get("begun") or m.get("unsure") or m.get("connection"):
                continue
            try:
                c = json.loads((self.folder / "new" / f"{id}.json").read_text())
            except (OSError, ValueError):
                continue
            if c.get("op") != "message" or bool(m.get("paste")) == self._pastes(c):
                continue
            if self._pastes(c):
                m.update(paste=True, left=[flat(self.harness.typeable(c["args"]["text"]))], parts=1)
            else:
                m.pop("paste", None)
                m["left"] = [p.strip() for p in given_pieces(c)]
                m["parts"] = len(m["left"])
            _write(self.folder / "sent" / f"{id}.json", m)

    def _hold(self, allow):
        import fcntl

        self.alive = open(os.open(self.folder / "watch.lock", os.O_RDWR | os.O_CREAT, 0o600), "r+")
        for left in range(20, -1, -1):  # a hook that looks at it at this moment holds it too, very briefly
            try:
                fcntl.flock(self.alive, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not left:
                    self.alive.close()
                    raise ValueError("Another watch already takes commands for this session.") from None
                time.sleep(0.05)
        self.alive.truncate(0)
        pushes = self.pushes or (
            ["message"] if getattr(self, "pane", None) else False
        )  # a list: those that the watch pastes (hook.py)
        self.alive.write(json.dumps({"allow": sorted(allow), "run": self.run, "pushes": pushes}))
        self.alive.flush()
        for hook in ("waits.hook", "acts.hook"):
            (self.folder / hook).unlink(missing_ok=True)
        # when the agent last ran something; commands of which we said that no hook holds them
        self.acted, self.unheld = None, set()
        self.began, self.prompted, self.told, self.ended = time.time(), None, False, False

    def close(self):
        """What nobody took yet will not be delivered any more. The hooks stop at once, as the lock goes."""
        self.alive.close()
        with self.pushing, self.lock:  # what is being handed over at this moment is noted first
            self.ended = True
            self.report()  # what the hooks did since the last round
            for id in self._withdraw([i for i, m in self.sent.items() if m["handed"]]):
                self._done(id, "undelivered", "the watch ended first")
            for id in list(self.sent):
                if self.sent[id].get("trying"):
                    continue  # tmux may have it: the next watch says so (_unsure), and nothing gives it again
                try:
                    (self.folder / "new" / f"{id}.json").unlink()
                except FileNotFoundError:
                    continue  # the harness has it, and the next watch can say whether it arrived
                self._done(id, "undelivered", "the watch ended first")
        try:
            self._send()
            # so that the console stops offering it at once
            self.send({"run": {"id": self.run}, "agents": [], "events": [], "allows": []})
        except (OSError, ValueError, RuntimeError) as e:
            self.say(f"Couldn't report what happened to the last commands: {type(e).__name__}")

    def _hooks_work(self):
        """Says once if the person wrote a prompt and the hook for messages did not start. An organization may allow
        only its own hooks."""
        if (
            not self.pushes
            and self.box.allow & set(WRITE)
            and not self.told
            and self.prompted
            and time.time() - self.prompted > 10
            and not (self.folder / "waits.hook").exists()
        ):
            self.told = True
            self.say(
                "No hook answered after the last prompt, so messages can't arrive. Hooks may be turned off here, or "
                "only managed hooks allowed."
            )

        if self.acted and time.time() - self.acted > 10 and not (self.folder / "acts.hook").exists():
            self._not_held()

    def _not_held(self):
        """The agent ran something and the hook for pause and stop was not asked."""
        if not self.unheld:
            self.say(
                "The agent ran a command without asking the hook, so pause and stop don't work yet. Open the "
                "session again and trust the hook."
            )
        self.unheld.add(None)
        try:
            s = json.loads((self.folder / "state.json").read_text())
        except (OSError, ValueError):
            return
        if (
            s["op"] in ("stop", "pause")
            and s["id"] not in self.unheld
            and not (self.folder / f"reported.{s['id']}").exists()
        ):
            self.unheld.add(s["id"])
            self._receipt(s["id"], "delivered", UNHELD)

    def _settle(self):
        """The newest stop, pause or resume becomes the state the hooks read. It is written before its command file
        goes, so a crash loses nothing."""
        waiting = []
        for f in (self.folder / "new").glob("*.json"):
            try:
                c = json.loads(f.read_text())
            except FileNotFoundError:
                continue  # a hook took this one, so it was a message
            if c["op"] in ("message", FROM_AGENT):  # accepted just before a crash
                self._taken(c)
            elif c["op"] in PAIRED:  # so was this, but for a watch whose key is gone
                f.unlink()
            if c["op"] in STATE_OPS:
                waiting.append((c["issued"], c["id"], f, c))
        for _, _, f, c in sorted(waiting, key=lambda w: w[:2]):
            # a harness without hooks stops at once, and keeps no state
            if c["op"] == "stop" and hasattr(self.harness, "halt"):
                f.unlink()  # at most once: a stop that came again later must not end a new turn
                self._halt(c)
                continue
            _write(self.folder / "state.json", {k: c[k] for k in ("id", "op", "by", "reason")})
            f.unlink()
            if c["op"] == "resume":
                self._receipt(c["id"], "applied")

    def _halt(self, c):
        try:
            n = self.harness.halt(self.session)
            self._receipt(c["id"], "applied", f"interrupted {n} that were at work" if n else "nothing was at work")
        except (OSError, ValueError, RuntimeError) as e:
            self._receipt(c["id"], "failed", f"{self.harness.TITLE} could not be stopped: {e}"[:300])

    def _taken(self, c):
        """Keeps what the session will be told, until its transcript shows it."""
        if c["id"] in self.sent:
            return
        self.sent[c["id"]] = {
            "left": [c["id"]]
            if self.pushes
            else [flat(self.harness.typeable(c["args"]["text"]))]
            if self._pastes(c)
            else [p.strip() for p in given_pieces(c)],
            **({"paste": True} if self._pastes(c) else {}),
            "parts": 1 if self.pushes or self._pastes(c) else len(given_pieces(c)),
            "at": time.time(),
            "expires": c["expires"] / 1000,
            "handed": False,
            **({"local": True} if c.get("local") else {}),
            **(
                {"connection": c["connection"], "name": c["name"], "run": c["run"], "said": c["args"]["text"]}
                if c["op"] == FROM_AGENT
                else {}
            ),
        }
        _write(self.folder / "sent" / f"{c['id']}.json", self.sent[c["id"]])
        self._receipt(c["id"], "taken", what=self._what(c["id"]))

    def _unsure(self, id, m, why):
        """A message that may or may not stand in the prompt, or may have been sent: nothing gives it again, and the
        console is told what the person may do. The transcript still says if it arrives."""
        m.pop("trying", None)
        m.update(handed=True, unsure=why)
        _write(self.folder / "sent" / f"{id}.json", m)
        (self.folder / "new" / f"{id}.json").unlink(missing_ok=True)
        (self.folder / "pasting" / f"{id}.json").unlink(missing_ok=True)
        self.say(f"A message from the console: {UNSURE[why]}{RECONCILE}")
        self._receipt(id, "taken", (UNSURE[why] + RECONCILE)[:300], self._what(id))

    def _pastes(self, c):
        # one of which a hook gave a part already (`part`, also from an older version) goes on by the hook
        return bool(self.pane) and c["op"] == "message" and not c.get("hook") and not c.get("part")

    def _paste(self):
        """Writes the operator's messages into the prompt of the session in tmux, the oldest first, while it is free.

        Each goes: queued -> trying (written down before tmux is asked) -> one of
          sent           handed: the transcript says when it arrives
          waits          nothing was written. Back to queued; after FREE, to the hook, which then gives it
          unsent/unsure  it may stand in the prompt, or have been sent. Handed, never given again by either way, and
                         the console says so (_unsure). So is one found in `trying` when a watch starts
        tmux not taking the text at all is a "waits" too, and tried again."""
        with self.pushing:
            with self.lock:
                new = (
                    []
                    if self.ended
                    else [
                        c
                        for c in map(self._read, (self.folder / "new").glob("*.json"))
                        if c and self._pastes(c) and c["id"] in self.sent and not self.sent[c["id"]]["handed"]
                    ]
                )
            for c in sorted(new, key=lambda c: (c["issued"], c["id"])):
                queued, aside = self.folder / "new" / f"{c['id']}.json", self.folder / "pasting" / f"{c['id']}.json"
                with self.lock:
                    m = self.sent.get(c["id"])
                    if not m:
                        continue
                    try:
                        # out of the hooks' sight first: from here on no hook can give it, also after a restart in
                        # another way, until a paste is known to have written nothing
                        os.rename(queued, aside)
                    except FileNotFoundError:
                        continue
                    m["trying"] = time.time()
                    _write(self.folder / "sent" / f"{c['id']}.json", m)
                try:
                    done = self.harness.paste(self.pane, c["args"]["text"])
                except OSError as e:
                    done, why = "waits", e
                else:
                    why = None
                with self.lock:
                    m = self.sent.get(c["id"])
                    if not m:
                        continue
                    early = m.pop("early", None)  # a line that looked like it, seen while tmux was at it
                    early_line = self.early.pop(c["id"], None)  # its uuid: claimed only if the paste wrote
                    if done == "waits":  # nothing was written: back in the queue
                        if early is not None and early_line is not None:
                            # the line seen meanwhile was the person's own: it never counts for a message
                            self.claimed[early_line] = {"at": time.time(), "id": None}
                            self._save_claims()
                        m.pop("trying", None)
                        _write(self.folder / "sent" / f"{c['id']}.json", m)
                        os.rename(aside, queued)
                        if why is not None:
                            self.failed = (
                                self.failed
                                or self.say(f"Couldn't write a message into tmux: {why}. Trying again.")
                                or True
                            )
                            return
                        if time.time() - m["at"] < FREE:
                            return  # those after it wait too, so that they come in order
                        m.pop("paste", None)
                        self.say(
                            "The prompt in tmux has not been free for a minute, as something is written or asked "
                            "there, so a message from the console goes through the hook."
                        )
                        m["left"] = [p.strip() for p in given_pieces(c)]
                        m["parts"] = len(m["left"])
                        _write(self.folder / "sent" / f"{c['id']}.json", m)
                        _write(self.folder / "new" / f"{c['id']}.json", {**c, "hook": True})
                        continue
                    self.failed = False
                    # also one that an earlier watch took, which would have given it through the hook
                    m.update(handed=True, paste=True, left=[flat(self.harness.typeable(c["args"]["text"]))])
                    if done == "sent":
                        m.pop("trying", None)
                        _write(self.folder / "sent" / f"{c['id']}.json", m)
                        aside.unlink(missing_ok=True)
                    else:
                        self._unsure(c["id"], m, done if done in UNSURE else "unsure")
                    if early is not None:
                        self._claim(early_line, c["id"])  # written with the final receipt, at once
                        self._done(c["id"], "delivered")

    def _what(self, id):
        return "agent_message" if self.sent[id].get("connection") else "command"

    def _done(self, id, status, reason=None):
        """The message's final receipt. It is written into the message's file before anything else, with the line that
        delivered it: after a restart the same receipt goes again, with the same id, and no other (__init__)."""
        m = self.sent[id]
        if "final" not in m:
            m.update(final=[status, reason], receipt=ulid(), wrote=ulid())
            _write(self.folder / "sent" / f"{id}.json", m)
        status, reason = m["final"]
        self._receipt(id, status, reason, self._what(id), m["receipt"])
        if status == "delivered" and self.sent[id].get("connection"):
            self._wrote(
                m.get("wrote") or ulid(),
                self.sent[id],
                "from_agent",
                "from_run",
                self.sent[id]["said"],
                self.sent[id]["connection"],
                message=id,
            )
        del self.sent[id]
        self.over.append(id)
        (self.folder / "new" / f"{id}.json").unlink(missing_ok=True)
        (self.folder / f"applied.{id}").unlink(missing_ok=True)  # what report would read: it is more than applied
        for f in self.folder.glob(f"gave.{id}.*"):
            f.unlink(missing_ok=True)

    def saw(self, line):
        """One line of the session's transcript. A message counts as delivered once its exact text is in what the
        session was given."""
        try:
            at = datetime.fromisoformat(
                str(line.get("timestamp") or line.get("created_at")).replace("Z", "+00:00")
            ).timestamp()
        except ValueError:
            return
        with self.lock:
            if self.pushes:
                now = self.harness.rests(line)
                self.rests = self.rests if now is None else now
            if at > self.began + 5 and self.harness.typed(line):
                self.prompted = at
            if (
                at > self.began + 5
                and hasattr(self.harness, "acts")
                and self.box.allow & set(CONTROL)
                and self.harness.acts(line)
            ):
                self.acted = at
            uid = line.get("uuid") if isinstance(line.get("uuid"), str) else None
            if uid is not None and uid in self.claimed:
                return  # read again, after a reconnect or a restart: it delivered what it delivers already
            if self.sent and self._pasted(line, at, uid):
                return  # each line counts once: what the watch pasted isn't also a hook's message
            if hasattr(self.harness, "handed"):
                self._handed(line, at, uid)
                return
            text = self.sent and self.harness.given(line)
            if not text:
                return
            # the longest first, and each piece of the text once: one message may be the start of another, or the same.
            # What the watch pasted is matched by _pasted alone
            for id, m, part in sorted(
                ((id, m, p) for id, m in self.sent.items() if not m.get("paste") for p in m["left"]),
                key=lambda x: (-len(x[2]), x[0]),
            ):
                # an earlier line with the same words was another message, and a part comes after the part before it:
                # nothing marks the parts of the operator's text, and one may be found inside another
                if part in text and at >= m["at"] - 2 and at > m.get("upto", 0):
                    text = text.replace(part, "\0", 1)
                    m["left"].remove(part)
                    m["upto"] = at
                    if m["left"]:
                        m["begun"] = True
                        _write(self.folder / "sent" / f"{id}.json", m)
                    else:
                        self._done(id, "delivered")

    def _claims(self):
        """The transcript lines (by uuid) that delivered a message or a part of one, for two days, with the message:
        read again, they deliver nothing. While the message's file is there, they are kept in it, written together
        with what they delivered (_claim); then here (_send)."""
        try:
            d = json.loads((self.folder / "claimed.json").read_text())
        except (OSError, ValueError):
            d = {}
        d = d if isinstance(d, dict) else {}
        d = {k: v if isinstance(v, dict) else {"at": v} for k, v in d.items()}  # written by an earlier version
        fresh = self._fresh(d)
        if len(fresh) != len(d):
            _write(self.folder / "claimed.json", fresh)
        return fresh

    @staticmethod
    def _fresh(d):
        now = time.time()
        return {k: v for k, v in d.items() if isinstance(v.get("at"), (int, float)) and now - v["at"] < 2 * 86400}

    def _claim(self, uid, id):
        """This line delivered (a part of) message `id`, and no other, ever. The caller writes the message's file, with
        this in it, in the same write as what the line delivered."""
        if uid is None:
            return
        self.claimed[uid] = {"at": time.time(), "id": id}
        self.sent[id].setdefault("lines", []).append(uid)

    def _save_claims(self):
        self.claimed = self._fresh(self.claimed)
        _write(self.folder / "claimed.json", self.claimed)

    def _gave(self, id, m):
        """Whether a hook gave the next part of this message that the transcript should show: take() marks each part
        it gives (gave.<id>.<part>), and the hook the whole message once it gave the last (applied, read by report)."""
        k = m.get("parts", len(m["left"])) - len(m["left"])
        if m["handed"] or (self.folder / f"gave.{id}.{k}").exists() or (self.folder / f"applied.{id}").exists():
            return True
        # 0.1.0.dev3 marked no part; its queue says which part comes next, so those before it were given
        return self._next_part(id) > k

    def _next_part(self, id):
        try:
            return int(json.loads((self.folder / "new" / f"{id}.json").read_text()).get("part") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            return 0

    def _handed(self, line, at, uid=None):
        """A line that shows one message that a hook gave, whole, with its sender (harness.handed): it delivers that
        message's next part, and nothing else, and only one that a hook is known to have given. Of two alike, the
        older first. A line of an older hook that gave several at once matches none of them; they become undelivered
        in time, and are not given twice."""
        h = self.sent and self.harness.handed(line)
        if not h:
            return
        operator, body = h
        for id, m in sorted(self.sent.items(), key=lambda x: (x[1]["at"], x[0])):
            if m.get("paste") or not m["left"] or bool(m.get("connection")) == operator:
                continue
            if m["left"][0] != body or at < m["at"] - 2 or at <= m.get("upto", 0) or not self._gave(id, m):
                continue
            m["left"].pop(0)
            m["upto"] = at
            self._claim(uid, id)
            if m["left"]:
                m["begun"] = True
                _write(self.folder / "sent" / f"{id}.json", m)  # the part, and the line that delivered it, at once
            else:
                self._done(id, "delivered")
            return

    def _pasted(self, line, at, uid=None):
        """Whether this line is the prompt that a paste of the watch sent: the whole of what a person sent equals the
        message, and its paste was begun. Of two alike, the older. While tmux is still at it, the line waits for what
        came of the paste (_paste)."""
        said = self.harness.prompt(line) if hasattr(self.harness, "prompt") else None
        if said is None:
            return False
        said = flat(said)
        for id, m in sorted(self.sent.items(), key=lambda x: (x[1]["at"], x[0])):
            if not m.get("paste") or not (m.get("trying") or m["handed"]) or "early" in m:
                continue
            if m["left"] != [said] or at < m["at"] - 2:
                continue
            if m.get("trying") and not m["handed"]:
                m["early"] = at
                self.early[id] = uid  # only in memory: what came of the paste decides (_paste)
                return True
            self._claim(uid, id)
            self._done(id, "delivered")
            return True
        return False

    def _overdue(self, now=None):
        now = now or time.time()
        for id, m in list(self.sent.items()):
            if self.pushes and m["handed"] and now > m["expires"] + 5:
                if self.rests and self._still_connected(m):  # it is the person's turn, however long that takes
                    continue
                if self._withdraw([id]):
                    self._done(
                        id,
                        "undelivered",
                        "the session did not take it in time: it is closed, or was at work all the while",
                    )
                    continue
            if now > m["expires"] + (HANDED if m["handed"] else 5):
                self._done(
                    id,
                    "undelivered",
                    "the session got only a part of it"
                    if m.get("begun")
                    else UNSURE[m["unsure"]] + ", and never showed up in the session"
                    if m.get("unsure") in UNSURE
                    else "it was handed to the session, but never showed up in it"
                    if m["handed"]
                    else "the session did not take it in time: it ended, or had no prompt since the hooks were added",
                )

    def _still_connected(self, m):
        """Whether the agent that wrote this may still write here. The operator always may."""
        return (
            not m.get("connection") or bool(self.links) and any(x["id"] == m["connection"] for x in self.links.live())
        )

    def _withdraw(self, ids):
        """Those of these messages that the harness still had and gave back."""
        if not self.pushes or not ids:
            return set()
        try:
            return self.harness.withdraw(self.session, ids)
        except (OSError, ValueError, KeyError) as e:
            self.say(f"Couldn't take messages back from {self.harness.TITLE}: {type(e).__name__}")
            return set()

    def _push(self):
        """Gives the harness what is new, the oldest first. What it doesn't take now is tried again in the next
        round."""
        with self.pushing:
            with self.lock:
                new = (
                    []
                    if self.ended
                    else [
                        c
                        for c in map(self._read, (self.folder / "new").glob("*.json"))
                        if c and c["id"] in self.sent and not self.sent[c["id"]]["handed"]
                    ]
                )
            for c in sorted(new, key=lambda c: (c["issued"], c["id"])):
                try:
                    self.harness.push(self.session, c["id"], framed(c))
                except (OSError, ValueError, KeyError) as e:
                    self.failed = (
                        self.failed
                        or self.say(f"{self.harness.TITLE} didn't take a message: {e}. Trying again.")
                        or True
                    )
                    return
                self.failed = False
                with self.lock:
                    if c["id"] in self.sent:
                        self.sent[c["id"]]["handed"] = True
                        _write(self.folder / "sent" / f"{c['id']}.json", self.sent[c["id"]])
                    (self.folder / "new" / f"{c['id']}.json").unlink(missing_ok=True)

    @staticmethod
    def _read(file):
        try:
            return json.loads(file.read_text())
        except (OSError, ValueError):
            return None

    def _say_why(self):
        """Once for each message that waits for the person, and again if they interrupt the session a second time."""
        for id, m in self.sent.items():
            waits = self.pushes and self.rests and m["handed"]
            if waits and not m.get("waits"):
                self._receipt(id, "taken", WAITS, self._what(id))
            m["waits"] = waits

    def _wrote(self, id, other, who, run, text, connection, **more):
        """The text of a message between agents, at each end. `from_agent`, not `from`: that is where the importer says
        "operator", and any session may be called so."""
        self.receipts.append(
            {
                "id": id,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "kind": "message",
                "agent_id": "main",
                "parent_id": None,
                "refs": None,
                "payload": {
                    who: other["name"],
                    run: other["run"],
                    "text": shape(text, self.capture),
                    "via": "connection",
                    "connection": connection,
                    **more,
                },
            }
        )

    def _receipt(self, id, status, reason=None, what="command", rid=None):
        if self.sent.get(id, {}).get("local"):  # swint's own note: nobody waits for it
            return
        self.receipts.append(
            {
                "id": rid or ulid(),
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "kind": "action_receipt",
                "agent_id": None,
                "parent_id": None,
                "payload": {what: id, "status": status, "reason": reason},
                "refs": None,
            }
        )

    def tick(self):
        """One round. Raises HTTPError, URLError or ConnectionError if swint doesn't answer; the next round carries
        on."""
        try:
            d = self.fetch("/v1/commands", run=self.run, after=self.after)
            with self.lock:
                if self.ended:
                    return
                self._round(d)
            if self.pushes:
                self._push()
            if self.pane:
                self._paste()
            if self.links:
                with self.lock:
                    self._asked_to_leave()
            if self.links and self.links.live():  # from here on other agents may write, and be written to
                d = self.fetch("/v1/agent-messages", run=self.run, after=self.read_to)
                with self.lock:
                    if self.ended:
                        return
                    self._letters(d)
        finally:  # an agent waits for its answer, also while swint gives none
            if self.links and not self.ended:
                for m, x in self.out.round():
                    with self.lock:
                        self._wrote(m["id"], x, "to", "to_run", m["text"], x["id"])
                if self.out.ended:  # swint refused a message because the connection has ended for good
                    with self.lock:
                        self._ended(list(self.out.ended.items()))
                    self.out.ended.clear()
        self._send()

    def _round(self, d):
        if any(e.get("key") not in self.box.keys for e in d["commands"]):
            self.box.keys = trusted_keys(self.pins, [k["public"] for k in self.fetch("/v1/control-keys")["keys"]])
        for e in d["commands"]:
            try:
                c = self.box.accept(e)
                if c["op"] == "message":
                    self._taken(c)
                elif c["op"] in PAIRED:
                    self._pair(c)
                else:
                    self._receipt(c["id"], "delivered")
                self.say(f"Command from {ascii(c['by'])}: {c['op']}")
            except Rejected as r:
                if r.reason != "already used":  # after a restart, everything unexpired comes again
                    self.say(f"refused a command: {r.reason}")
                    if r.id:
                        self._receipt(r.id, "rejected", r.reason)
        self.after = d["next"]
        self._settle()
        self.report()

    def _tell_links(self):
        """The live connections, for `swint edge` on this machine to see that one is on or gone. Only names and runs."""
        if not self.links:
            return
        now = [{"run": x["run"], "name": x["name"], "in": x["in"], "out": x["out"]} for x in self.links.live()]
        _write(self.folder / "links.json", {"links": now})

    def _note(self, text):
        """Tells the session something about its connections, as a message of swint's own. It stays on this machine:
        swint gets no receipt for it."""
        now = int(time.time() * 1000)
        c = {"id": ulid(), "op": "message", "run": self.run, "args": {"text": text}, "by": "swint", "reason": None}
        c |= {"issued": now, "expires": now + 3600_000, "local": True}
        _write(self.folder / "new" / f"{c['id']}.json", c)
        self._taken(c)

    def _pair(self, c):
        (self.folder / "new" / f"{c['id']}.json").unlink(missing_ok=True)
        if c["op"] == "connect":
            x = self.links.join(c)
            arrows = (
                "each may write to the other"
                if x["in"] and x["out"]
                else "this session may write to it"
                if x["out"]
                else "it may write to this session"
            )
            self.say(
                f"connected with {ascii(x['name'])} until "
                f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(x['ends'] / 1000))}: {arrows}"
            )
            self._note(connected_note(x))
        else:
            self._leave(c["args"]["connection"])
        self._tell_links()
        self._receipt(c["id"], "applied")

    def _leave(self, connection, why="removed"):
        """Ends a connection on this side, and takes back what came along it that the session wasn't given yet."""
        gone = self.links.leave(connection)
        if gone:
            again = "" if why == "removed" else " A person can connect you again."
            self._note(
                f"swint: your connection with {shown_name(gone['name'])} {ENDED.get(why, ENDED['expired'])}.{again}"
            )
        from_it = [id for id, m in self.sent.items() if m.get("connection") == connection]
        taken_back = self._withdraw([id for id in from_it if self.sent[id]["handed"]])
        for id in from_it:  # what the session has not been given yet
            if id in taken_back or (self.folder / "new" / f"{id}.json").exists():
                self._done(id, "undelivered", "the connection was removed")
        return gone

    def _asked_to_leave(self):
        """`swint edge -r` on this machine: the person ends this session's connection with another run, here and at
        swint. No console is needed to take a connection away."""
        f = self.folder / "leave.json"
        try:
            run = json.loads(f.read_text())["run"]
        except (OSError, ValueError, KeyError, TypeError):
            return
        f.unlink(missing_ok=True)
        for x in [x for x in self.links.live() if x["run"] == run]:
            self._leave(x["id"])
            self._receipt(x["id"], "removed", what="connection")
            self.say(f"Removed the connection with {ascii(x['name'])}, as asked on this machine.")
        self._tell_links()

    def _ended(self, ended):
        """Connections that swint says nothing goes along any more, [(id, why)]: this watch forgets them, so that
        `swint edge` no longer counts them and a person can connect the two anew."""
        ended = [(id, why) for id, why in ended if id in self.links.open]
        for id, why in ended:
            name = self._leave(id, why)["name"]
            again = "" if why == "removed" else " `swint edge` connects them again."
            self.say(f"The connection with {ascii(name)} {ENDED.get(why, ENDED['expired'])}.{again}")
        if ended:
            self._tell_links()

    def _letters(self, d):
        """What other agents wrote. A command's id is kept for as long as it could come again, and so is theirs."""
        why = d.get("why") if isinstance(d.get("why"), dict) else {}
        self._ended([(id, why.get(id, "removed")) for id in d.get("ended", [])])
        for e in d["messages"]:
            try:
                c, now = self.links.read(e), int(time.time() * 1000)
                if c["id"] in self.box.seen["ids"] or (self.box.new / f"{c['id']}.json").exists():
                    continue
                _write(self.box.new / f"{c['id']}.json", c)
                self.box.seen = {
                    **self.box.seen,
                    "ids": {**{i: t for i, t in self.box.seen["ids"].items() if t > now}, c["id"]: c["expires"]},
                }
                _write(self.box.seen_file, self.box.seen)
                self.links.took(c)
                self._taken(c)
                self.say(f"Message from the agent {ascii(c['name'])}")
            except Rejected as r:
                self.say(f"Refused a message from another agent: {r.reason}")
                if r.id:
                    self._receipt(r.id, "rejected", r.reason, "agent_message")
        self.read_to = d["next"]

    def report(self):
        for f in self.folder.glob("applied.*"):
            id = f.name.split(".", 1)[1]
            if id in self.sent:  # handed to the harness; the transcript says whether the session got it
                self.sent[id]["handed"] = True
                _write(self.folder / "sent" / f"{id}.json", self.sent[id])
            elif not (self.folder / f"reported.{id}").exists():
                self._receipt(id, "applied")
                (self.folder / f"reported.{id}").touch(mode=0o600)
            f.unlink()
        for f in self.folder.glob("read.*"):  # the agent asked for it itself, through `swint mcp`
            if f.name.split(".", 1)[1] in self.sent:
                self._done(f.name.split(".", 1)[1], "delivered")
            f.unlink()
        self._overdue()
        self._say_why()
        self._hooks_work()

    def _send(self):
        if self.receipts:
            batch = self.receipts[:500]
            self.send({"run": {"id": self.run}, "agents": [], "events": batch})
            with self.lock:
                del self.receipts[: len(batch)]
                # only now: after a crash before this, the transcript is read again and says the same
                if not self.receipts and self.over:  # their files go: the lines that delivered them are kept here
                    self._save_claims()
                while self.over and not self.receipts:
                    (self.folder / "sent" / f"{self.over.pop()}.json").unlink(missing_ok=True)

    def loop(self, stop, every=2.0):
        quiet = False
        while not stop.wait(every):
            try:
                self.tick()
                quiet = False
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    return self.say(
                        "NOT taking commands. This machine's key can't listen for them; it needs the listen scope."
                    )
                quiet = quiet or self.say(f"Can't fetch commands (HTTP {e.code}). Still trying.") or True
                stop.wait(retry_after(e))  # and then the usual pause
            # an answer of another shape too: the next round tries again
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
                quiet = quiet or self.say(f"Can't fetch commands ({type(e).__name__}). Still trying.") or True


def listen(session, send, c, **kw):
    """Start listening beside a watched session. Raises ValueError if another watch does already."""
    listener = Listener(session, send, c, **kw)
    threading.Thread(target=listener.loop, args=(threading.Event(),), name="swint-commands", daemon=True).start()
    return listener
