"""`swint runner`: starts swarms that an operator launches from the console, on this machine (docs/runner.md,
docs/runner-protocol.md).

The network supplies signed commands and values, never a program, a path or an environment variable: those come from a
config that a person at this machine wrote. Its limits hold whatever is signed. Nothing here is a sandbox."""

import base64
import binascii
import json
import os
import re
import signal
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import sealed, template
from .client import answer, check_url, clean, opener, retry_after, ulid
from .commands import (
    Rejected,
    _amount,
    _args_ok,
    _write,
    check_time,
    open_envelope,
    too_long,
    trusted_keys,
    verify,
)
from .redact import redact_text

from .runner_child import FINAL, MESSAGES, Child, _signal_all, ledger
from .runner_config import FOLDER, LOGIN, MAX_DESIGN, PROTOCOL, _safe, _sha, rehearsed
from .runner_config import Setup  # noqa: F401  for whoever makes a runner without a file, as the server's tests do

RUN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")  # it names a folder here, so it is narrower than what the API takes
DAY = 24 * 3600
LOST = 30 * 60  # seconds without an answer of swint after which live runs are stopped
DIED = "the runner stopped while it was running"
OPS = ("launch", "decide", "stop", "message", "inject")


class Api:
    def __init__(self, url, key, ca=None):
        self.url, self.key, self.ca, self.opener = check_url(url), key, ca, opener(ca)

    def __call__(self, method, path, body=None, key=None, **params):
        q = f"?{urllib.parse.urlencode(params)}" if params else ""
        req = urllib.request.Request(
            self.url + path + q,
            method=method,
            data=None if body is None else json.dumps(clean(body)).encode(),
            headers={"Authorization": f"Bearer {key or self.key}", "Content-Type": "application/json"},
        )
        with self.opener.open(req, timeout=10) as r:
            return answer(r)


def login(path=None):
    path = Path(path or LOGIN)
    _safe(path, "the runner's login", secret=True)
    d = json.loads(path.read_text())
    return Api(d["url"], d["key"], d.get("ca"))


def stored(folder=FOLDER):
    return {f.parent.name: json.loads(f.read_text()) for f in (Path(folder) / "runs").glob("*/record.json")}


class Refused(Exception):
    """A launch that cannot go on, before anything has started."""


class Runner:
    def __init__(self, setup, api, folder=FOLDER, say=lambda m: print(m, flush=True), clock=time.monotonic):
        # a trial with zeros: raises Unsupported if ML-DSA cannot be checked on this machine
        verify("ml-dsa-65", bytes(1952), b"", bytes(3309))
        self.s, self.api, self.folder, self.say, self.clock = setup, api, Path(folder), say, clock
        (self.folder / "runs").mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.folder, 0o700)
        self._only_one()
        self.lock, self.children, self.keys, self.run_keys = threading.RLock(), {}, {}, {}
        self.after, self.heard, self.beat = 0, clock(), None
        self.receipts, self.refusals, self.notes, self.measured = [], [], [], []
        self.seal = sealed.mine(self.folder / "seal.key") if setup.stored else None
        self.about = None  # what swint was last told of this machine
        self.seen_file = self.folder / "seen.json"
        # an unreadable one is an error on purpose
        self.seen = json.loads(self.seen_file.read_text()) if self.seen_file.exists() else {}
        self.records = stored(self.folder)
        for r in self.records.values():
            if r["state"] not in FINAL:  # a runner that died; its runs are ended, never taken over
                _signal_all(r["mark"], signal.SIGKILL)
                if r.get("measured"):
                    # swint keeps each once
                    self.measured += [(r["run"], call) for call in ledger(self.folder / "runs" / r["run"])]
                self._save({**r, "state": "failed", "why": DIED})

    def _only_one(self):
        import fcntl

        self.held = open(os.open(self.folder / "lock", os.O_RDWR | os.O_CREAT, 0o600), "w")
        try:
            fcntl.flock(self.held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("a runner is already running here") from None

    def _save(self, r):
        with self.lock:
            self.records[r["run"]] = r
            _write(self.folder / "runs" / r["run"] / "record.json", r)

    # ---- commands

    def poll(self):
        d = self.api("GET", "/v1/runner/commands", after=self.after)
        if any(e.get("key") not in self.keys for e in d["commands"]):
            self.keys = trusted_keys(self.s.pins, [k["public"] for k in self.api("GET", "/v1/control-keys")["keys"]])
        for e in d["commands"]:
            try:
                self.take(e)
            except Rejected as r:
                if r.reason != "already used":
                    self.say(f"refused a command: {r.reason}")
        self.after = d["next"]

    def take(self, envelope, now=None):
        """Check one command and act on it. Raises Rejected, after noting the reason for the console."""
        now = int(time.time() * 1000) if now is None else now
        c = open_envelope(envelope, self.keys)
        run, op = c["run"], c["op"]
        try:
            if c["project"] != self.s.project or op not in OPS:
                raise Rejected("not for this runner", c["id"])
            if too_long(c["args"]):
                raise Rejected(too_long(c["args"]), c["id"])
            if not _args_ok(op, c["args"]) or (run == "*" and op != "stop") or (run != "*" and not RUN.fullmatch(run)):
                raise Rejected("malformed", c["id"])
            if op == "launch" and c["args"]["runner"] != self.s.name:
                raise Rejected("not for this runner", c["id"])
            check_time(c, now)
            if c["id"] in self.seen:
                raise Rejected("already used", c["id"])
            self.seen = {**{i: t for i, t in self.seen.items() if t > now}, c["id"]: c["expires"]}
            _write(self.seen_file, self.seen)  # before anything happens: a crash may lose a command, never repeat one
            self.say(f"command from {ascii(c['by'])}: {op}")
            if op == "launch":
                return self.launch(c)
            for child in [x for k, x in self.children.items() if run in (k, "*")]:
                if op in MESSAGES:
                    child.message(c)  # a message has receipts of its own: one for the runner, one for each agent
                    continue
                if op == "stop":
                    child.stop("operator")
                else:
                    child.decide(c)
                self.receipts.append((child.r["run"], c["id"], "delivered", None))
            if run != "*" and run not in self.children:
                raise Rejected("the run is not running", c["id"])
        except Rejected as r:
            if r.reason not in ("already used", "not for this runner"):
                if op == "launch" and RUN.fullmatch(run) and run not in self.records:
                    self.refusals.append((run, r.reason))
                elif op != "launch":
                    self.receipts.append((run, c["id"], "rejected", r.reason))
            raise

    def committed(self):
        """Dollars of the last 24 hours: a run counts in full until it has finished cleanly, and for good if it never
        said what it spent."""
        since = time.time() - DAY
        return sum(
            r["spent"] if r["state"] == "finished" and (r.get("reported") or r["spent"]) else r["usd"]
            for r in self.records.values()
            if r["mode"] == "live" and r["state"] != "refused" and (r["started"] > since or r["state"] not in FINAL)
        )

    def launch(self, c):
        a, run = c["args"], c["run"]
        t = self._allowed(c)
        spec = self._spec(c, t)
        live = a["mode"] == "live"
        folder = self.folder / "runs" / run
        folder.mkdir(mode=0o700)
        r = {
            "run": run,
            "name": a["name"],
            "template": t.id,
            "sha256": a["design_sha256"] if t is self.s.designs else t.sha256,
            "by": c["by"],
            "mode": a["mode"],
            "usd": a["usd"] or 0,
            "minutes": a["minutes"],
            "spent": 0,
            "estimated": False,
            "state": "accepted",
            "why": None,
            "told": None,
            "started": time.time(),
            "mark": os.urandom(16).hex(),
        }
        self._save(r)
        key = child = None
        try:
            self.api("POST", f"/v1/runner/runs/{run}/state", {"state": "accepted", "spec": spec})
            r["told"] = "accepted"
            key = self.api("POST", f"/v1/runner/runs/{run}/key", {})["key"]
            stored, usd = {}, a["usd"]
            for p in self.s.lacks(t, spec) if live else ():
                try:
                    stored[p], usd = self.given(run, p, r, usd)
                except Refused as e:  # before anything has started, and nothing was spent
                    self._save({**r, "state": "refused", "why": str(e)[:500]})
                    return
            if usd != a["usd"]:
                self._spends_less(r, a["usd"], usd)
            start = self._start(a, t, spec, run, key, usd)
            child = Child(
                t, r, start, self._save, self.say, self.clock, self.s, self.receipts, self.notes, self.measured, stored
            )
            child.start(folder)
        # swint did not answer, or the program cannot start: this launch is over either way
        except (OSError, ValueError, KeyError) as e:
            if child and child.gateway:
                child.gateway.close()
            self._save(
                {
                    **r,
                    "state": "failed",
                    "why": "the program could not be started"
                    if key
                    else f"swint did not give a key for the run ({type(e).__name__})",
                }
            )
            return
        self.run_keys[run] = key
        with self.lock:
            self.children[run] = child
        self.say(f"started {run}: {t.id}, {a['mode']}" + (f", at most ${a['usd']}" if live else ""))

    def _allowed(self, c):
        """What the launch is of: a template that is listed here, or the designs. Raises Rejected if this machine does
        not allow it."""
        a, run = c["args"], c["run"]

        def check(ok, why):
            if not ok:
                raise Rejected(why, c["id"])

        check(self.s.trust, "launches from the console are turned off on this runner")
        check(run not in self.records and not (self.folder / "runs" / run).exists(), "that run id was used before")
        design = "design_sha256" in a
        t = self.s.designs if design else self.s.templates.get(a["template"])
        check(t, "this runner does not take designs" if design else "the template is not listed here")
        live = a["mode"] == "live"
        check(not live or t.live, f"{'designs' if design else 'this template'} may only run dry here")
        check(a["minutes"] <= t.max_minutes, f"more than the {t.max_minutes} minutes allowed here")
        check(not live or a["usd"] <= t.max_usd, f"more than the ${t.max_usd} a run may spend here")
        check(
            not live or design or rehearsed(self.records, t.sha256),
            "this template has not finished a dry run on this runner yet; do one first",
        )
        with self.lock:
            check(
                sum(r["state"] not in FINAL for r in self.records.values()) < self.s.max_running, "the runner is busy"
            )
            check(
                not live or self.committed() + a["usd"] <= self.s.max_usd_per_day,
                f"more than the ${self.s.max_usd_per_day} a day allowed here",
            )
        return t

    def _spec(self, c, t):
        """What the program is to do. Raises Rejected unless it is made of the very template or design that was
        signed."""
        a, run = c["args"], c["run"]
        try:
            if t is self.s.designs:
                t.check()
                raw = self.design(a["design_sha256"], c["id"])
                return t.build(raw, a, run)
            if not _sha(t.check()) == t.sha256 == a["template_sha256"]:
                raise Rejected("the template is not the one that was shown", c["id"])
            return template.build(t.t, t.change, a, run)
        except (ValueError, OSError) as e:
            raise Rejected(
                str(e)[:500] if isinstance(e, ValueError) else "a file of the template is missing", c["id"]
            ) from None

    def _spends_less(self, r, asked, usd):
        """A stored key has less left than the launch asked for: the console hears of it, and the run counts with
        that."""
        self.notes.append(
            (
                r["run"],
                {
                    "type": "alert",
                    "severity": "warning",
                    "summary": f"The stored key has ${usd:g} of its limit left this month, so this run may "
                    f"spend that instead of ${asked:g}.",
                    "by": "swint runner",
                },
            )
        )
        r["usd"] = usd
        self._save(r)

    def _start(self, a, t, spec, run, key, usd):
        """The first line that the program gets (docs/runner-protocol.md)."""
        return {
            "type": "start",
            "protocol": PROTOCOL,
            "run": run,
            "name": a["name"],
            "mode": a["mode"],
            "limits": {**({"usd": usd} if a["mode"] == "live" else {}), "minutes": a["minutes"]},
            "spec": spec,
            **({"design": t.start()} if t is self.s.designs else {}),
            "swint": {"url": self.api.url, "key": key, **({"ca": self.api.ca} if self.api.ca else {})},
        }

    def given(self, run, provider, r, usd):
        """(the stored key of a provider for this run, what it may spend with it). Raises Refused with words for the
        person."""
        try:
            d = self.api("POST", f"/v1/runner/runs/{run}/stored-key", {"provider": provider})
            got = json.loads(
                sealed.unseal(
                    self.seal,
                    sealed.for_run(self.s.project, run, self.s.name, provider, d["id"]),
                    base64.b64decode(d["sealed"], validate=True),
                )
            )
            key, receipt, most = got["key"], got["receipt"], got["usd"]
            if not (
                isinstance(key, str)
                and key.isascii()
                and key.isprintable()
                and re.fullmatch(r"[0-9a-f]{64}", receipt)
                and _amount(most)
            ):
                raise ValueError
        except urllib.error.HTTPError as e:
            try:
                why = str(json.loads(e.read(10_000))["detail"])[:300] if e.code == 409 else f"HTTP {e.code}"
            except (OSError, ValueError, KeyError, TypeError):
                why = f"HTTP {e.code}"
            raise Refused(f"no key for {provider}: {why}") from None
        except (OSError, ValueError, KeyError, TypeError, binascii.Error) as e:
            raise Refused(f"no key for {provider}: swint gave none that can be used ({type(e).__name__})") from None
        r["stored"] = [*r.get("stored", []), [d["id"], receipt]]
        return key, min(usd, most)

    def design(self, sha256, id):
        """The text of a design, which swint only keeps: what counts is the hash that was signed."""
        try:
            raw = self.api("GET", f"/v1/runner/designs/{sha256}")["text"].encode()
        except (OSError, ValueError, KeyError, AttributeError) as e:
            raise Rejected(f"swint did not give the design ({type(e).__name__})", id) from None
        if len(raw) > MAX_DESIGN or _sha(raw) != sha256:
            raise Rejected("the design is not the one that was signed", id)
        return raw

    # ---- what the main thread does, several times a second, and never over the network

    def guard(self):
        lost = self.clock() - self.heard > LOST
        for run, child in list(self.children.items()):
            if lost and child.r["mode"] == "live":
                child.stop("lost")
            if child.guard():
                with self.lock:
                    del self.children[run]
                why = child.r["why"]
                self.say(f"{run}: {child.r['state']}" + (f" ({ascii(why)})" if why else ""))
                if child.r["mode"] == "live" and not child.r.get("reported"):
                    self.say(
                        f"{run}: it never reported any spending, so it counts in full, ${child.r['usd']}, toward "
                        "the day's limit. Check the provider's own figures"
                    )

    # ---- what the network thread does

    def report(self):
        """States and receipts, until swint has them."""
        # a run that ends from here on may have receipts still to come
        was = {r["run"]: r["state"] for r in list(self.records.values())}
        while self.refusals:
            self._state(self.refusals[0][0], {"state": "refused", "why": self.refusals[0][1]})
            self.refusals.pop(0)
        while self.measured:
            run = self.measured[0][0]
            some = [c for r, c in self.measured[:200] if r == run]
            self._taken(f"/v1/runner/runs/{run}/calls", {"calls": some})
            sent = {c["id"] for c in some}
            self.measured[:200] = [x for x in self.measured[:200] if x[1]["id"] not in sent]
        while self.receipts:
            run, id, status, why, *agent = self.receipts[0]
            self._event(
                run,
                "action_receipt",
                {
                    "command": id,
                    "status": status,
                    "reason": why and redact_text(why),
                    **({"agent": agent[0]} if agent else {}),
                },
            )
            self.receipts.pop(0)
        while self.notes:
            self._event(self.notes[0][0], "annotation", self.notes[0][1])
            self.notes.pop(0)
        for r in list(self.records.values()):
            state = r["state"]
            if r["told"] != state and was.get(r["run"]) == state:
                self._state(
                    r["run"],
                    {
                        "state": state,
                        **({"takes": r["takes"]} if state == "running" and r.get("takes") else {}),
                        "why": r["why"] and redact_text(r["why"]),
                        "spent": r["spent"],
                        "estimated": r["estimated"],
                        **({"measured": True} if r.get("measured") else {}),
                    },
                )
                if state in FINAL:
                    if r["why"] != DIED:
                        self._cost(r)
                    r.pop("stored", None)
                r["told"] = state
                self._save(r)

    def _cost(self, r):
        """Tells the key service what the run has cost, so that it no longer counts at its cap. Only what the gateway
        measured to its end."""
        for id, secret in r.get("stored", []) if r["state"] != "refused" else ():
            usd = repr(round(r["spent"], 9))
            self._taken(
                f"/v1/runner/runs/{r['run']}/stored-key/spent",
                {"key": id, "usd": usd, "mac": sealed.receipt(secret, r["run"], id, usd)},
            )

    def _event(self, run, kind, payload):
        if run in self.run_keys:
            self._taken(
                "/v1/ingest",
                {
                    "run": {"id": run},
                    "events": [
                        {
                            "id": ulid(),
                            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "kind": kind,
                            "payload": payload,
                        }
                    ],
                },
                key=self.run_keys[run],
            )

    def _taken(self, path, body, **kw):
        """Sends it, and lets go of what swint will never take."""
        try:
            self.api("POST", path, body, **kw)
        except urllib.error.HTTPError as e:
            if e.code >= 500 or e.code == 429:
                raise

    def _state(self, run, body):
        try:
            self.api("POST", f"/v1/runner/runs/{run}/state", body)
        except urllib.error.HTTPError as e:
            if e.code not in (404, 409, 422):  # those will never be taken: the launch is gone, or it is past that state
                raise
            self.say(f"swint did not take the state of {run}: HTTP {e.code}")

    def tick(self):
        self.poll()
        self.report()
        now = self.clock()
        if self.beat is None or now - self.beat >= 15:
            self.api(
                "POST",
                "/v1/runner/heartbeat",
                {
                    "runs": [
                        {"run": k, "spent": x.r["spent"], "estimated": x.r["estimated"]}
                        for k, x in list(self.children.items())
                    ]
                },
            )
            self.beat = now
        self.heard = self.clock()

    def announce(self):
        """Tells swint what this machine offers, again when that changed: a key may have been added or removed."""
        try:
            about = {**self.s.public(), **self.s.taking(self.seal)}
        except ValueError:  # a file with keys that is being changed, or that others can read by now: a launch says so
            return
        if about != self.about:
            self.api("PUT", "/v1/runner", about)
            self.about = about

    def talk(self, end, every=2.0):
        quiet = False
        while not end.wait(every):
            try:
                self.tick()
                self.announce()
                quiet = quiet and bool(self.say("swint answers again"))
            # an answer of another shape too: the next round tries again
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
                if not quiet:
                    self.say(
                        "no answer from swint "
                        f"({f'HTTP {e.code}' if isinstance(e, urllib.error.HTTPError) else type(e).__name__}); still "
                        "trying"
                    )
                quiet = True
                end.wait(retry_after(e))  # and then the usual pause

    def serve(self, end):
        """Until `end` is set. Then every run is stopped before this returns."""
        over = threading.Event()
        net = threading.Thread(target=self.talk, args=(over,), name="swint-runner", daemon=True)
        net.start()
        while not end.wait(0.2):
            self.guard()
        self.s.trust = False  # no new ones from here on
        while self.children:
            for child in list(self.children.values()):
                child.stop("runner")
            self.guard()
            time.sleep(0.1)
        over.set()
        net.join(15)
        try:
            self.report()
        except (OSError, ValueError, KeyError):
            pass  # the next start reports it


def serve(setup, api, say=lambda m: print(m, flush=True)):
    runner = Runner(setup, api, say=say)
    runner.announce()
    if runner.seal:
        say(
            f"takes keys for {', '.join(setup.stored)} that are stored in swint, for live runs. The key service "
            f"must know this machine: python -m swint_keys enroll {setup.project} {setup.name} "
            f"{sealed.sha(sealed.public_of(runner.seal))}"
        )
    end = threading.Event()
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, lambda *_: end.set())
    say(
        f"runner {setup.name}: {len(setup.templates)} template(s); launches from the console are "
        f"{'ON' if setup.trust else 'off'}; at most ${setup.max_usd_per_day} in 24 hours"
    )
    runner.serve(end)


def attempt(listed, fields, change, say=lambda m: print(m, flush=True), minutes=None):
    """`--try`: one dry run that plays the runner's part, without swint. True if the program kept to the protocol and
    finished."""
    import tempfile

    run, minutes = f"try-{ulid()}", minutes or listed.max_minutes
    args = {"name": "Trial", "fields": fields, "change": change, "mode": "dry-run", "usd": None, "minutes": minutes}
    r = {
        "run": run,
        "mode": "dry-run",
        "usd": 0,
        "minutes": minutes,
        "spent": 0,
        "estimated": False,
        "state": "accepted",
        "why": None,
        "mark": os.urandom(16).hex(),
    }
    start = {
        "type": "start",
        "protocol": PROTOCOL,
        "run": run,
        "name": "Trial",
        "mode": "dry-run",
        "limits": {"minutes": minutes},
        "spec": template.build(listed.t, listed.change, args, run),
        "swint": None,
    }
    folder = Path(tempfile.mkdtemp(prefix="swint-try-"))
    child = Child(listed, r, start, lambda r: say(f"{r['state']}" + (f": {ascii(r['why'])}" if r["why"] else "")), say)
    child.start(folder)
    try:
        while not child.guard():
            time.sleep(0.1)
    except KeyboardInterrupt:
        child.stop("operator")
        while not child.guard():
            time.sleep(0.1)
    say(f"alerts that waited for a person: {len(child.alerts)}; what it wrote to stderr is in {folder / 'stderr.log'}")
    return r["state"] == "finished"
