#!/usr/bin/env python3
"""Watches the AI Village (theaidigest.org/village) through its public, read-only API and sends what happens there to
swint.

It only reads. Each village day is a run of the swarm "ai-village". See README.md for what is sent and how it is
mapped."""

import argparse
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "client"))
from swint.client import Transport, clean, iso, opener, ulid  # noqa: E402
from swint.redact import clip, shape  # noqa: E402

API = "https://theaidigest.org/village/api"
VILLAGE = "00ebc425-074c-466f-ab2d-5aa2efa445aa"  # the main village
PAGE = "https://theaidigest.org/village"
EVERY, IDLE, SLOWEST = 60, 600, 900  # seconds between requests: in a village day, after it, and after errors
GONE = 410  # swint's answer for a day that it has deleted
QUIET = timedelta(hours=3)  # a day with no event for this long is over
MAX_BYTES, MAX_PAGES, TEXT = 64 * 1024 * 1024, 20, 100_000
BATCH, BATCH_BYTES = 500, 1_500_000  # the server takes 2,000 events and 4 MB
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")


class SourceError(Exception):
    """The village did not answer usefully. `wait` is how long it asked us to stay away, if it did."""

    def __init__(self, why, wait=0):
        super().__init__(why)
        self.wait = wait


class Refused(Exception):
    """swint refuses the key or the address: trying again cannot help."""


def log(*words):
    print(datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), *words, flush=True)


class Source:
    """The village's API. GET only, one request at a time, and never sooner than `gap` seconds after the last."""

    def __init__(self, user_agent, village=VILLAGE, gap=EVERY, open=None, sleep=time.sleep, clock=time.monotonic):
        self.agent, self.village, self.gap, self.open = user_agent, village, gap, open or opener().open
        self.sleep, self.clock, self.last = sleep, clock, None

    def get(self, path, **query):
        if self.last is not None:
            self.sleep(max(0, self.gap - (self.clock() - self.last)))
        url = f"{API}/{path}" + ("?" + urllib.parse.urlencode(query) if query else "")
        try:
            with self.open(
                urllib.request.Request(url, headers={"User-Agent": self.agent, "Accept": "application/json"}),
                timeout=60,
            ) as r:
                raw = r.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as e:
            after = e.headers.get("Retry-After", "") if e.headers else ""
            raise SourceError(
                f"the village answered HTTP {e.code}", min(int(after), 86400) if after.isdigit() else 0
            ) from None
        except (OSError, http.client.HTTPException) as e:
            raise SourceError(f"the village is unreachable ({type(getattr(e, 'reason', e)).__name__})") from None
        finally:
            self.last = self.clock()
        if len(raw) > MAX_BYTES:
            raise SourceError("the village's answer is too large")
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            raise SourceError("the village's answer is not JSON") from None
        if not isinstance(data, dict):
            raise SourceError("the village's answer is not an object")
        return data

    def events(self, **query):
        """(day, events oldest first, last index) of one day, all pages."""
        found, day, last = {}, None, None
        for page in range(1, MAX_PAGES + 1):
            d = self.get("events", villageId=self.village, **query, **({"page": page} if page > 1 else {}))
            if not isinstance(d.get("events"), list):
                raise SourceError("the village's answer has no events")
            if page == 1:
                day, last = d.get("windowDate"), d.get("lastEventIndex")
            for e in d["events"]:
                if usable(e):
                    found[e["id"]] = e
            if d.get("hasMore") is not True:
                break
        else:
            raise SourceError("the village's answer has too many pages")
        got = sorted(found.values(), key=lambda e: e["eventIndex"])
        if not whole(last):
            last = got[-1]["eventIndex"] if got else None
        return (day if isinstance(day, str) and DAY.match(day) else None), got, last

    def days(self):
        d = self.get(f"villages/{self.village}/active-dates").get("dates")
        return sorted(x for x in d if isinstance(x, str) and DAY.match(x)) if isinstance(d, list) else []

    def agents(self):
        d = self.get("overview").get("agents")
        return (
            {
                a["id"]: {"name": text(a.get("name"))[:200], "model": text(a.get("model"))[:128]}
                for a in d
                if isinstance(a, dict) and isinstance(a.get("id"), str) and ID.match(a["id"])
            }
            if isinstance(d, list)
            else {}
        )


def text(v):
    return v if isinstance(v, str) else ""


def whole(v):
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def when(v):
    """The time of an event, or None. Python 3.8 does not read the Z."""
    try:
        t = datetime.fromisoformat(re.sub(r"Z$", "+00:00", v))
        return t if t.tzinfo and 2020 <= t.year < 2100 else None
    except (TypeError, ValueError):
        return None


def usable(e):
    return (
        isinstance(e, dict)
        and isinstance(e.get("id"), str)
        and bool(ID.match(e["id"]))
        and whole(e.get("eventIndex"))
        and when(e.get("createdAt")) is not None
        and isinstance(e.get("data"), dict)
        and isinstance(e["data"].get("actionType"), str)
    )


def event_id(ts, key):
    """The same event always gets the same id, so sending it twice stores it once."""
    return ulid(ts.timestamp(), int.from_bytes(hashlib.sha256(key.encode()).digest()[:10], "big"))


class Names:
    """Finds the agents a text mentions with @: by full name, or by the name without its family where only one agent
    fits."""

    def __init__(self, agents):
        short, self.ids = {}, {}
        for id, a in agents.items():
            name = a["name"].lower()
            if name:
                self.ids[name] = id
                tail = re.split(r"[ -]", name, maxsplit=1)[-1]
                if len(tail) >= 4 and re.search(r"\d", tail):
                    short.setdefault(tail, set()).add(id)
        for tail, ids in short.items():
            if len(ids) == 1:
                self.ids.setdefault(tail, next(iter(ids)))
        names = "|".join(re.escape(n) for n in sorted(self.ids, key=len, reverse=True))
        self.rx = re.compile(rf"(?<!\w)@({names})(?![\w]|[.-]\w)", re.I) if names else None

    def __call__(self, s, but=None):
        found = (
            [self.ids[m.group(1).lower()] for m in self.rx.finditer(s) if m.group(1).lower() in self.ids]
            if self.rx
            else []
        )
        return [x for x in dict.fromkeys(found) if x != but][:50]


class Mapper:
    """Turns the village's events into swint's."""

    def __init__(self, salt, rooms, capture="redacted", thinking=False):
        self.salt, self.rooms, self.capture, self.thinking = bytes.fromhex(salt), rooms, capture, thinking
        self.agents, self.mentions, self.viewers = {}, Names({}), {}

    def know(self, agents):
        self.agents = agents
        self.mentions = Names(agents)

    def learn(self, events):
        """Room names appear only when an agent changes rooms, and a viewer may be answered by name: read both first."""
        for e in events:
            d = e["data"]
            for id, name in (
                (d.get("roomId"), d.get("roomName")),
                (d.get("previousRoomId"), d.get("previousRoomName")),
            ):
                if isinstance(id, str) and ID.match(id) and text(name):
                    self.rooms[id] = name[:100]
            if d["actionType"] == "USER_TALK" and text(d.get("speakerName")).strip():
                self.viewer(d["speakerName"])

    def viewer(self, name):
        name = name.strip()
        alias = "viewer-" + hmac.new(self.salt, name.lower().encode(), hashlib.sha256).hexdigest()[:8]
        if len(name) >= 3 and name.lower() not in self.mentions.ids:
            self.viewers[name.lower()] = alias
        return alias

    def say(self, v):
        s = text(v)
        if self.viewers and s:
            names = "|".join(re.escape(n) for n in sorted(self.viewers, key=len, reverse=True))
            s = re.sub(
                rf"(?<!\w)({names})(?!\w)", lambda m: self.viewers.get(m.group(1).lower(), "viewer"), s, flags=re.I
            )
        s = clip(s, TEXT)
        return s if self.capture == "full" else shape(s, self.capture, TEXT)

    def room(self, id):
        id = id if isinstance(id, str) and ID.match(id) else None
        return {"room": self.rooms.get(id) or id} if id else {}

    def map(self, e):
        d, t = e["data"], when(e["createdAt"])
        who = next((x for x in (d.get("agentId"), d.get("speakerId")) if isinstance(x, str) and ID.match(x)), None)
        what, extra = d["actionType"], []
        base = {"source_id": e["id"], "source_index": e["eventIndex"], **self.room(d.get("roomId"))}
        used = {
            k: d[f] for k, f in (("input_tokens", "inputTokens"), ("output_tokens", "outputTokens")) if whole(d.get(f))
        }
        if used:
            base["source_usage"] = used
        if isinstance(d.get("cost"), (int, float)) and not isinstance(d["cost"], bool):
            base["source_cost"] = {"value": d["cost"], "unit": "unknown"}
        output = d.get("output")
        if self.thinking and isinstance(output, dict) and text(output.get("thinking")):
            base["thinking"] = self.say(output["thinking"])

        if what == "AGENT_TALK":
            kind, body = (
                "message",
                {"text": self.say(d.get("content")), "mentions": self.mentions(text(d.get("content")), who)},
            )
        elif what == "USER_TALK":
            who, kind = None, "message"
            body = {
                "from": self.viewer(text(d.get("speakerName"))),
                "text": self.say(d.get("content")),
                "mentions": self.mentions(text(d.get("content"))),
            }
        elif what == "CONSOLIDATE":
            kind, body = (
                "annotation",
                {
                    "type": "goal",
                    "text": self.say(d.get("nextShortDisplayedSessionGoal")),
                    "goal": self.say(d.get("nextSessionGoal")),
                },
            )
            if isinstance(d.get("computerUseSessionId"), str) and ID.match(d["computerUseSessionId"]):
                body["session"] = d["computerUseSessionId"]
        elif what == "PAUSE":
            kind, body = "annotation", {"type": "pause", "seconds": d["seconds"] if whole(d.get("seconds")) else None}
        elif what == "ENTER_ROOM":
            kind, body = (
                "annotation",
                {
                    "type": "room",
                    "left": self.room(d.get("previousRoomId")).get("room"),
                    "present": self.say(d.get("currentRooms")),
                },
            )
        elif what == "SEARCH_HISTORY":
            kind, body = (
                "tool_call",
                {
                    "tool": "search_history",
                    "call_id": e["id"],
                    "input": {
                        "query": self.say(d.get("query")),
                        "from": text(d.get("startDate"))[:10],
                        "to": text(d.get("endDate"))[:10],
                    },
                },
            )
            extra = [
                (
                    "tool_result",
                    {"call_id": e["id"], "output": self.say(d.get("answerToQuery")), "is_error": False},
                    "result:",
                )
            ]
        else:  # new here: its fields may hold a viewer's name, so only that it happened is sent
            kind, body = "annotation", {"type": "other", "action": re.sub(r"\W", "", what)[:64]}
        out = [
            {"id": event_id(t, mark + e["id"]), "ts": iso(t), "kind": k, "agent_id": who, "payload": p}
            for k, p, mark in [(kind, {**base, **body}, "")] + extra
        ]
        return clean(out)

    def agent(self, id):
        a = self.agents.get(id, {})
        return {"id": id, "kind": "observed", **{k: v for k, v in a.items() if v}}


class State:
    """What was sent so far, in a file only this user can read. It is written after swint has accepted the events."""

    def __init__(self, path, keep=True):
        self.path, self.v, self.keep = Path(path), {}, keep
        if self.path.exists():
            self.v = json.loads(self.path.read_text())
        self.v.setdefault("salt", secrets.token_hex(16))  # viewers' names cannot be found again without it
        for k, empty in (
            ("rooms", {}),
            ("done", []),
            ("day", None),
            ("since", None),
            ("last", None),
            ("finished", False),
        ):
            self.v.setdefault(k, empty)

    def save(self, **change):
        self.v.update(change)
        if not self.keep:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(self.v, f)
        os.replace(tmp, self.path)


class Collector:
    def __init__(self, source, send, state, mapper, now=lambda: datetime.now(timezone.utc)):
        self.source, self.send, self.state, self.map, self.now = source, send, state, mapper, now
        self.asked = None
        state.v["since"] = None  # after a restart the day is read again: the names of its viewers are not kept

    # ---------- to swint
    def run(self, day, **config):
        return {
            "id": f"ai-village:{day}",
            "name": f"AI Village, {day}",
            "swarm": "ai-village",
            "swarm_name": "AI Village",
            "config": {
                "kind": "asset",
                "asset": "ai-village",
                "source": f"{PAGE}?date={day}",
                "day": day,
                "edges": "derived",
                **config,
            },
        }

    def post(self, body):
        """Sends a batch. One that swint cannot take is halved until the event at fault is alone, and that one
        is left out."""
        status = self.send(body)
        if status == GONE:  # only after a long break, and then the day is being read from its beginning
            status = self.send({**body, "again": True})
            if status == GONE:
                raise ConnectionError("swint is still deleting what it had of this day")
        if status is None:
            return
        n = len(body["events"])
        if status not in (400, 413, 422) or not n:
            raise Refused(f"swint answered HTTP {status}")
        if n == 1:
            return log("left out one event that swint refused:", body["events"][0]["id"])
        for part in (body["events"][: n // 2], body["events"][n // 2 :]):
            self.post(
                {
                    **self.batch(body["run"], part, body["heartbeat"]),
                    **({"agents": body["agents"]} if body["run"]["config"]["kind"] == "monitor" else {}),
                }
            )

    def batch(self, run, events, heartbeat=False):
        # one without an event here would count as seen now
        here = dict.fromkeys(e["agent_id"] for e in events if e["agent_id"])
        return {"run": run, "agents": [self.map.agent(x) for x in here], "events": events, "heartbeat": heartbeat}

    def deliver(self, run, events, heartbeat=False):
        self.names(events)
        self.map.learn(events)
        part, size, n = [], 0, 0
        mapped = [x for raw in events for x in self.map.map(raw)]
        for e in mapped:
            bytes_ = len(json.dumps(e))
            if part and (len(part) >= BATCH or size + bytes_ > BATCH_BYTES):
                self.post(self.batch(run, part))
                part, size = [], 0
            part.append(e)
            size, n = size + bytes_, n + 1
        if part or heartbeat:
            self.post(self.batch(run, part, heartbeat))
        return n

    def finish(self, day, run, last):
        if last:
            t = when(last)
            self.post(
                self.batch(
                    run,
                    [
                        {
                            "id": event_id(t, f"finished:{day}"),
                            "ts": iso(t),
                            "kind": "state",
                            "agent_id": None,
                            "payload": {"state": "finished"},
                        }
                    ],
                )
            )

    def alive(self):
        """Says that somebody still looks, also when the village is quiet or doesn't answer: swint deletes what nobody
        has watched for a long time."""
        s = self.state.v
        if s["day"] and s["last"]:
            self.post({"run": self.run(s["day"]), "agents": [], "events": [], "heartbeat": True})

    def names(self, events):
        """Reads who the agents are: at the start, and when a new one appears, but at most once an hour."""
        ids = {x for e in events for x in (e["data"].get("agentId"), e["data"].get("speakerId")) if isinstance(x, str)}
        if ids - set(self.map.agents) and (self.asked is None or self.now() - self.asked > timedelta(hours=1)):
            self.asked = self.now()
            self.map.know(self.source.agents() or self.map.agents)

    # ---------- from the village
    def whole_day(self, day, **config):
        got_day, events, _ = self.source.events(date=day)
        if got_day not in (None, day):
            raise SourceError("the village answered with another day")
        run = self.run(day, **config)
        n = self.deliver(run, events)
        self.finish(day, run, events[-1]["createdAt"] if events else None)
        log(f"{day}: {len(events)} events read, {n} sent, finished")

    def backfill(self, days):
        """Past days, oldest first. The latest day is left to `poll`, which reads all of it."""
        dates = self.source.days()
        first = (self.now().date() - timedelta(days=days)).isoformat()
        for day in [d for d in dates[:-1] if d >= first and d not in self.state.v["done"]]:
            self.whole_day(day, backfilled_at=iso(self.now()))
            self.done(day)

    def done(self, day):
        self.state.save(done=sorted({*self.state.v["done"], day})[-400:])

    def poll(self):
        """Reads what is new, and returns how many seconds to wait at least."""
        s = self.state.v
        day, events, last = self.source.events(**({"sinceEventIndex": s["since"]} if s["since"] is not None else {}))
        if not day:
            raise SourceError("the village's answer names no day")
        if s["day"] and day != s["day"]:  # a new day: the old one may have gone on after the last look
            self.whole_day(s["day"])
            self.done(s["day"])
            self.state.save(day=None, since=None, last=None, finished=False)
            day, events, last = self.source.events()
            if not day:
                raise SourceError("the village's answer names no day")
        newest = events[-1]["createdAt"] if events else s["last"]
        over = bool(newest) and self.now() - when(newest) > QUIET
        run = self.run(day)
        n = self.deliver(run, events, heartbeat=bool(newest) and not over)
        if over and not s["finished"]:
            self.finish(day, run, newest)
            log(f"{day}: over")
        self.state.save(day=day, since=last if last is not None else s["since"], last=newest, finished=over)
        if over:
            self.alive()
        if events:
            log(f"{day}: {len(events)} new events, {n} sent")
        return IDLE if over or not newest else EVERY


def forever(c, days=0, once=False, sleep=time.sleep):
    wait, filled = EVERY, not days
    while True:
        try:
            if not filled:
                c.backfill(days)
                filled = True
            pause = wait = c.poll()
        # nothing is lost: the state moves on only after swint has accepted
        except (SourceError, ConnectionError, http.client.HTTPException) as e:
            if once:
                raise
            try:
                c.alive()
            except ConnectionError:
                pass  # swint doesn't answer either
            wait = min(max(wait * 2, EVERY), SLOWEST)
            pause = max(wait, getattr(e, "wait", 0))
            log(f"{e or type(e).__name__}; trying again in {pause} s")
        if once:
            return
        sleep(pause)


def sender(url, key):
    t = Transport(url, key, timeout=60)

    def send(body):
        before = len(t.failed)
        t.send(body)
        return t.failed[-1][0] if len(t.failed) > before else None

    return send


def read_key(path):
    p = Path(path).expanduser()
    if stat.S_IMODE(p.stat().st_mode) & 0o077:
        sys.exit(f"{p} can be read by other users: chmod 600 it first")
    return p.read_text().strip()


def days_arg(v):
    n = int(v)
    if not 0 <= n <= (date.today() - date(2025, 4, 1)).days:
        raise argparse.ArgumentTypeError("more days than the village has existed")
    return n


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--user-agent",
        required=True,
        help="how to introduce ourselves to the village; say who runs this and how to reach them",
    )
    p.add_argument("--url", help="address of the swint API")
    p.add_argument("--key-file", help="file with an ingest key, readable only by you")
    p.add_argument("--state", default="~/.local/state/swint-assets/ai-village.json")
    p.add_argument(
        "--backfill",
        type=days_arg,
        default=0,
        metavar="DAYS",
        help="first read the days of this many past days, one a minute",
    )
    p.add_argument("--capture", choices=("metadata", "redacted", "full"), default="redacted")
    p.add_argument("--thinking", action="store_true", help="also send the agents' published reasoning")
    p.add_argument("--once", action="store_true", help="look once, then stop")
    p.add_argument("--dry-run", action="store_true", help="read the village, send nothing and keep no state")
    a = p.parse_args(argv)
    if not a.dry_run and not (a.url and a.key_file):
        p.error("--url and --key-file are needed, unless it is a --dry-run")
    state = State(Path(a.state).expanduser(), keep=not a.dry_run)
    send = (
        (lambda body: log(f"would send {len(body['events'])} events of {len(body['agents'])} agents"))
        if a.dry_run
        else sender(a.url, read_key(a.key_file))
    )
    c = Collector(
        Source(a.user_agent),
        send,
        state,
        Mapper(state.v["salt"], state.v["rooms"], a.capture, a.thinking),
    )
    try:
        forever(c, a.backfill, a.once)
    except KeyboardInterrupt:
        log("stopped")
    except (Refused, SourceError, ConnectionError) as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
