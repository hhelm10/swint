"""Sends one session as it grows: for harnesses that write a session to files with one JSON object a line, each with a
`timestamp` or `created_at`."""

import hashlib
import heapq
import json
import os
import time

from .client import ServerError, accepted, spool, ulid
from .redact import redact

BEAT = 30  # seconds between heartbeats; three missed ones read as disconnected


def event_id(ts, uid, part):
    """The same for the same part of the same line, however often it is read."""
    h = int(hashlib.sha256(f"{uid}:{part}".encode()).hexdigest()[:20], 16)
    return ulid(ts.timestamp(), h)


class Tail:
    """One transcript file, read from an offset onwards as it grows."""

    def __init__(self, path, start=0):
        self.path, self.start, self.pos, self.last = path, start, start, ""

    def lines(self, start=None, end=None):
        """(time, path, offset after the line, parsed line) for each whole line; one still being written waits."""
        with open(self.path, "rb") as f:
            # the file was written anew and is shorter now: from the start, and the ids keep events from counting twice
            if start is None and os.fstat(f.fileno()).st_size < self.pos:
                self.pos = 0
            f.seek(self.pos if start is None else start)
            while end is None or f.tell() < end:
                line = f.readline()
                if not line.endswith(b"\n"):
                    return
                try:
                    d = json.loads(line)
                except ValueError:
                    d = None
                if not isinstance(d, dict):
                    d = {}
                # lines without a time keep their place
                self.last = str(d.get("timestamp") or d.get("created_at") or self.last)
                yield self.last, str(self.path), f.tell(), d


def stream(
    path,
    session,
    others,
    transport,
    follow=False,
    batch=500,
    offsets=None,
    log=print,
    poll=1.0,
    seen=None,
    allows=None,
    watch_key=None,
    once=False,
):
    """Send one session with its subagents, in the order things happened.

    `session` turns lines into what is sent:
      .run          the run, empty until its id is known
      .line(d)      the events for one line of `path`
      .edges        edges that wait to be sent
      .body(events) the batch for these events
      .polled()     optional: events from elsewhere, asked for before each look at the files while following

    `others(known)` gives (path, line) for each further file that belongs to the session and is not in `known`, such as
    a subagent's. `line` is what `.line` is for `path`.

    `seen` is called with each line of the session itself, earlier ones too. `offsets` (a dict) remembers how far each
    file was sent, so a restart resumes. While following, a heartbeat says that the watcher is there even if the agent
    is idle. It comes
    from this loop, not a thread of its own, so it stops if the watching does. `allows` goes with it: what the console
    may do, and the key that the watch signs its agent's messages with. `once` ends it after what is there already, as
    `swint --dry-run` does."""
    beating = {
        "heartbeat": True,
        **({"allows": sorted(allows)} if allows else {}),
        **({"watch_key": watch_key} if watch_key else {}),
    }
    tails, reads, pending, sent, beat = {}, {}, [], 0, None

    def add(p, line):
        k = str(p)
        t = tails[k] = Tail(p, offsets[k] if offsets is not None and k in offsets else 0)
        reads[k] = line
        for _, _, _, d in t.lines(0, t.start):  # read again for the run and agents, without resending events
            line(d)
            if seen and p == path:
                seen(d)

    def body_of(events):
        """Names, folders and branches are in no event, so no capture level covers them."""
        body = session.body(events)
        return {**body, "run": redact(body["run"]), "agents": redact(body["agents"])}

    def send(body, what):
        """If swint has deleted the session, all of it goes again: the new lines alone would be half a session. The
        first batch of a session that starts at its beginning says so, and swint takes such a one back."""
        nonlocal whole
        if not accepted(transport, {**body, "again": True} if whole else body, what):
            if offsets is not None:
                for k in tails:
                    offsets[k] = 0
            raise ConnectionError(
                "swint is still deleting what it had of this session"
                if whole
                else "swint had deleted this session, as nothing new had come for a long time. It is sent again from "
                "its beginning"
            )
        whole = False

    def flush():
        nonlocal pending, sent, beat
        while (pending or session.edges) and session.run:
            body, now = body_of(pending), len(pending)
            if session.edges:  # on a restart also those of lines sent before; their ids do not change
                body["edges"], session.edges = session.edges[:1000], session.edges[1000:]
            try:
                send({**body, **beating} if follow else body, "batch")
                sent += now
                beat = time.monotonic()
            except ServerError as e:  # one bad batch must not block the rest
                log(
                    f"{e}; set {now} events aside in {spool(body, transport)}, carrying on (`swint flush` resends them)"
                )
            pending = []
        if offsets is not None:
            for k, t in tails.items():
                offsets[k] = t.pos
        if hasattr(session, "settled"):  # what came from elsewhere is sent, or set aside: it may go
            session.settled()

    add(path, session.line)
    whole = tails[str(path)].start == 0
    while True:
        for p, line in others(tails):
            add(p, line)
        if follow and hasattr(session, "polled"):  # what came from elsewhere than the files, such as a hook
            pending.extend(session.polled())
        for _, p, pos, d in heapq.merge(*(t.lines() for t in tails.values()), key=lambda x: x[0]):
            pending.extend(reads[p](d))
            if seen and p == str(path):
                seen(d)
            tails[p].pos = pos
            if len(pending) >= batch:
                flush()
        flush()
        if once or not follow:
            break
        if session.run.get("id") and (beat is None or time.monotonic() - beat >= BEAT):
            try:
                send({**body_of([]), **beating}, "heartbeat")
            except ServerError:
                pass  # swint was reached but had an error: the next heartbeat tries again
            beat = time.monotonic()
        time.sleep(poll)
    log(f"{path.name}: {sent} events sent for run {session.run.get('id')}")
    return sent
