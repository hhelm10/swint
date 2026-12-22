"""Writing to another agent that a person connected (PROTOCOL.md, section 8). `swint watch` holds the connections of its
session, signs what the session's agent writes and checks what others wrote to it. Who may be written to comes only from
the signed connection. The key and the connections are kept in the session's own folder (mode 0700, files 0600), so
that a watch started again, as by `swint upgrade`, keeps them until they end."""

import base64
import json
import os
import time
import urllib.error

from .client import ulid
from .commands import (
    _write,
    FROM_AGENT,
    MAX_MESSAGE,
    MAX_PAYLOAD,
    SIGS,
    SKEW,
    ULID,
    WATCH_KEY,
    Rejected,
    Unsupported,
    fingerprint,
    key_id,
    too_long,
    verify_all,
    watch_key,
)
from .redact import redact_text

PREFIX = b"swint-agent-message-v1\n"
HOUR, LONGEST = 3600 * 1000, 7 * 24 * 3600 * 1000  # how long a message may wait and a connection last, in ms
# taken from one session in a minute. The API lets 10 through; this only stops a clear excess, whatever clocks and
# waiting do
MINUTE, MOST = 60 * 1000, 40
TRY = 15  # seconds to reach swint before the agent is told that it failed
WAIT = TRY + 10  # and as long as the agent's call waits for an answer at most


class Key:
    """The key pair of a session's watches: the one in `saved`, or a new one that is written there."""

    def __init__(self, saved=None):
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
        except ImportError:
            raise Unsupported from None
        try:
            k = json.loads(saved.read_text())
            self.ed = Ed25519PrivateKey.from_private_bytes(base64.b64decode(k["ed25519"]))
            self.ml = MLDSA65PrivateKey.from_seed_bytes(base64.b64decode(k["ml-dsa-65"]))
        except (AttributeError, OSError, ValueError, KeyError, TypeError):  # none, or not one we can read
            self.ed, self.ml = Ed25519PrivateKey.generate(), MLDSA65PrivateKey.generate()
            if saved is not None:
                raw = {"ed25519": self.ed.private_bytes_raw(), "ml-dsa-65": self.ml.private_bytes_raw()}
                _write(saved, {n: base64.b64encode(b).decode() for n, b in raw.items()})
        self.public = self.ed.public_key().public_bytes_raw() + self.ml.public_key().public_bytes_raw()
        self.text, self.shown = WATCH_KEY + base64.b64encode(self.public).decode(), fingerprint(self.public)

    def seal(self, message):
        p = json.dumps(message, ensure_ascii=False).encode()
        return {
            "v": 2,
            "key": key_id(self.public),
            "payload": base64.b64encode(p).decode(),
            "sigs": {
                name: base64.b64encode(k.sign(PREFIX + p)).decode()
                for name, k in (("ed25519", self.ed), ("ml-dsa-65", self.ml))
            },
        }


class Links:
    """The connections of one session, as its watch knows them. With a folder, they outlast the watch."""

    def __init__(self, run, project, folder=None):
        self.run, self.project = run, project
        self.saved = folder / "edges.json" if folder else None
        self.key = Key(folder / "edge-key.json" if folder else None)
        # id -> connection; removed ones; run -> when what it wrote was issued
        self.open, self.gone, self.taken = {}, set(), {}
        try:
            was = json.loads(self.saved.read_text())
            if was["key"] == self.key.text:  # made for this key, so still ours
                self.open = {x["id"]: {**x, "key": watch_key(x["key"])} for x in was["open"]}
                self.gone = set(was["gone"])
        except (AttributeError, OSError, ValueError, KeyError, TypeError):
            pass
        self.live()

    def save(self):
        if self.saved is None:
            return
        now = int(time.time() * 1000)
        _write(
            self.saved,
            {
                "key": self.key.text,
                "open": [{**x, "key": x["text"]} for x in self.open.values()],
                "gone": sorted(self.gone)[-200:],
                "at": now,
            },
        )

    def join(self, c):
        """Takes part in a connection, from a `connect` command that was checked. Returns it, or raises Rejected."""
        a, (me, other) = c["args"], (c["args"]["a"], c["args"]["b"])
        first = me["run"] == self.run
        me, other = (me, other) if first else (other, me)
        if me["run"] != self.run:
            raise Rejected("for two other sessions", c["id"])
        if me["key"] != self.key.text:
            raise Rejected("made for an earlier watch of this session", c["id"])
        if a["connection"] in self.gone:
            raise Rejected("that connection was removed", c["id"])
        if c["expires"] > int(time.time() * 1000) + LONGEST + SKEW:
            raise Rejected("a connection lasts 7 days at most", c["id"])
        for id in [id for id, x in self.open.items() if x["run"] == other["run"] and id != a["connection"]]:
            # two sessions have one connection at a time, so this one is from before the other watch was started again
            del self.open[id]
        x = self.open[a["connection"]] = {
            "id": a["connection"],
            "run": other["run"],
            "name": other["name"],
            "key": watch_key(other["key"]),
            "text": other["key"],
            "by": c["by"],
            "ends": c["expires"],
            "out": first or a["ways"] == "both",
            "in": not first or a["ways"] == "both",
        }
        self.save()
        return x

    def leave(self, id):
        self.gone.add(id)
        x = self.open.pop(id, None)
        self.save()
        return x

    def live(self, now=None):
        now = int(time.time() * 1000) if now is None else now
        ended = [id for id, x in self.open.items() if x["ends"] <= now]
        for id in ended:
            del self.open[id]
        if ended:
            self.save()
        return list(self.open.values())

    def find(self, to):
        """The connection to the agent of that name. Raises ValueError, with the names there are."""
        out = [x for x in self.live() if x["out"]]
        names = [x["name"] for x in out]
        called = lambda x: f"{x['name']} ({x['run']})" if names.count(x["name"]) > 1 else x["name"]
        fit = [x for x in out if to in (x["name"], x["run"], called(x))]
        if len(fit) != 1:
            raise ValueError(
                f"You can write to: {', '.join(map(called, out))}."
                if out
                else "You are not connected to any agent that you can write to. Only a person can connect you, in "
                "the swint console."
            )
        return fit[0]

    def write(self, to, text, now=None):
        """(the message, its envelope, the connection, whether a secret was taken out)"""
        x, now = self.find(to), int(time.time() * 1000) if now is None else now
        clean = redact_text(text)
        n = max(len(text), len(clean))  # a mark can be longer than the secret it stands for
        if n > MAX_MESSAGE:
            raise ValueError(
                f"That message has {n:,} characters, and {MAX_MESSAGE:,} is the most. Shorten it, or send it as "
                "several."
            )
        if not clean.strip() or any(c == "\0" or "\ud800" <= c <= "\udfff" for c in clean):
            raise ValueError("A message needs some text, and only characters that are text.")
        m = {
            "id": ulid(),
            "project": self.project,
            "connection": x["id"],
            "from": self.run,
            "to": x["run"],
            "text": clean,
            "issued": now,
            "expires": min(now + HOUR, x["ends"]),
        }
        return m, self.key.seal(m), x, clean != text

    def read(self, envelope, now=None):
        """What another agent wrote, once its watch is known to have signed it for a connection that is open. Raises
        Rejected."""
        now = int(time.time() * 1000) if now is None else now
        try:
            if (
                envelope["v"] != 2
                or len(envelope["payload"]) > MAX_PAYLOAD * 4 // 3 + 4
                or set(envelope["sigs"]) != set(SIGS)
            ):
                raise ValueError
            payload = base64.b64decode(envelope["payload"], validate=True)
            sigs = {k: base64.b64decode(v, validate=True) for k, v in envelope["sigs"].items() if len(v) <= 5000}
            m = json.loads(payload.decode())
            if any(len(sigs[k]) != n for k, (_, n) in SIGS.items()) or set(m) != {
                "id",
                "project",
                "connection",
                "from",
                "to",
                "text",
                "issued",
                "expires",
            }:
                raise ValueError
            if (
                not all(isinstance(m[k], str) for k in ("id", "connection", "text"))
                or not all(type(m[k]) is int for k in ("issued", "expires"))
                or not ULID.fullmatch(m["id"])
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise Rejected("malformed") from None
        self.live(now)
        x = self.open.get(m["connection"])
        if not x:
            # without its id: nobody whom this session knows has said that this is the id of a message
            raise Rejected("no such connection")
        if not verify_all(x["key"], PREFIX + payload, sigs):
            raise Rejected("not signed by the watch that was connected")

        def no(why):
            raise Rejected(why, m["id"])

        if (m["project"], m["from"], m["to"]) != (self.project, x["run"], self.run):
            no("for another session")
        if not x["in"]:
            no("this connection goes only the other way")
        if m["expires"] <= now:
            no("expired")
        if m["issued"] > now + SKEW or m["expires"] - m["issued"] > HOUR:
            no("from the future, or waits longer than an hour")
        if too_long(m):
            no(too_long(m))
        if not m["text"].strip():
            no("malformed")
        before = self.taken[x["run"]] = [t for t in self.taken.get(x["run"], []) if t > now - 2 * HOUR]
        if sum(m["issued"] - MINUTE < t <= m["issued"] for t in before) >= MOST:
            no("far too many in a minute")
        return {
            "op": FROM_AGENT,
            "id": m["id"],
            "name": x["name"],
            "run": x["run"],
            "connection": x["id"],
            "args": {"text": m["text"]},
            "issued": m["issued"],
            "expires": min(m["expires"], x["ends"]),
        }

    def took(self, c):
        self.taken.setdefault(c["run"], []).append(c["issued"])


# ---------- between `swint mcp`, which the agent calls, and the watch: files in the session's folder


def ask(folder, to, text, wait=WAIT, poll=0.2):
    """For `swint mcp`: leaves a message for the watch and returns (what became of it, whether it was sent)."""
    from .commands import _write
    from .hook import allowed

    if not allowed(str(folder), "connect"):
        return "Not sent: no `swint watch` beside this session lets it write to other agents.", False
    out, id = folder / "out", ulid()
    out.mkdir(exist_ok=True, mode=0o700)
    _write(out / f"{id}.json", {"to": to, "text": text, "at": time.time()})
    end, there = time.monotonic() + wait, out / f"{id}.answer"

    def answer():
        try:
            a = json.loads(there.read_text())
        except FileNotFoundError:
            return None
        there.unlink(missing_ok=True)  # the watch tidies up here too
        return a["says"], a["sent"]

    while time.monotonic() < end and allowed(str(folder), "connect"):
        got = answer()
        if got:
            return got
        time.sleep(poll)
    try:
        os.unlink(out / f"{id}.json")  # whoever removes it decides: after this the watch cannot send it
        return "Not sent: the watch beside this session ended or did not answer.", False
    except FileNotFoundError:
        # the watch has it, and may have answered just now
        return answer() or ("It is not known whether this was sent.", False)


class Outgoing:
    """What the agent wrote, until swint has taken or refused it. `ask` uses the same folder at the same time, so any
    file in it can be gone at any moment."""

    def __init__(self, folder, links, post):
        self.folder, self.links, self.post, self.held = folder / "out", links, post, {}
        self.failed = {}  # id -> what happened when it was last tried
        self.ended = {}  # connection -> why swint said it has ended for good, when it refused a message on it
        self.folder.mkdir(exist_ok=True, mode=0o700)

    def answer(self, id, sent, says):
        from .commands import _write

        self.held.pop(id, None), self.failed.pop(id, None)
        _write(self.folder / f"{id}.answer", {"sent": sent, "says": says})

    def round(self):
        """Sends what waits, oldest first. Returns [(message, connection)] that swint took."""
        for f in sorted(self.folder.glob("*.json")):
            try:
                d = json.loads(f.read_text())
                f.unlink()
                if d["at"] < time.time() - WAIT:  # left by one that was killed: nobody wants it sent any more
                    continue
                self.held[f.stem] = (d["at"], *self.links.write(d["to"], d["text"]))
            except FileNotFoundError:
                continue  # taken back
            except (ValueError, KeyError, TypeError) as e:
                self.answer(f.stem, False, f"Not sent. {e}")
        for f in self.folder.glob("*.answer"):  # nobody waits for it any more
            try:
                if f.stat().st_mtime < time.time() - 120:
                    f.unlink()
            except FileNotFoundError:
                pass  # read in this moment
        done = []
        away = None  # why swint does not take any now. The others then wait too, so that they keep their order
        for id, (at, m, envelope, x, cut) in sorted(self.held.items()):
            if x["id"] not in self.links.open:
                self.answer(id, False, "Not sent: the connection has ended.")
                continue
            # its agent stops waiting soon, and nothing may go out that it was told is not sent
            late = time.time() - at > TRY
            if away or late:
                if late:
                    self.answer(id, False, away or self.failed.get(id) or "Not sent: swint did not answer in time.")
                continue
            try:
                # the same envelope each time, so that it can arrive once at most
                said = self.post("/v1/agent-messages", envelope)
                refused = said["refused"]
                if refused and isinstance(said.get("ended"), str):
                    self.ended[x["id"]] = said["ended"]
            except urllib.error.HTTPError as e:
                if e.code == 429 or e.code >= 500:
                    away = self.failed[id] = "Not sent, as far as is known: swint " + (
                        "gets too many requests from this machine at the moment."
                        if e.code == 429
                        else "is not well at the moment."
                    )
                    continue
                refused = f"swint answered HTTP {e.code}"
            except (OSError, ValueError, KeyError):
                away = self.failed[id] = "Not sent, as far as is known: swint could not be reached."
                continue
            if refused:
                self.answer(id, False, f"Not sent: {refused}.")
            else:
                done.append((m, x))
                self.answer(
                    id,
                    True,
                    f"Sent to {x['name']}. It is shown there as from you, and approves nothing. An answer comes as "
                    "a message, if there is one."
                    + (
                        " Something in it looked like a secret and was replaced by a [redacted] mark before it was "
                        "sent."
                        if cut
                        else ""
                    ),
                )
        return done
