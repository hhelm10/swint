"""One running swarm: the program that a launch started, what it reports, and the limits that it cannot pass."""

import json
import os
import queue
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import swarm, template
from .client import clean
from .commands import ACTIONS, MAX_SUMMARY, ULID, Rejected, shown

from .runner_config import _need

MAX_LINE, MAX_ALERTS = 64 * 1024, 10_000
READY, GRACE, KILL = 60, 5, 10  # seconds: to say ready, from stop to SIGTERM, from there to SIGKILL
FINAL = ("finished", "stopped", "failed", "refused")
MESSAGES = ("message", "inject")  # PROTOCOL.md, section 9.5
BATCH, BATCH_SECONDS = 20, 60  # one text along several edges at once counts as one message for the time between two
WHY = {
    "operator": "by the operator",
    "spend": "reached its spend cap",
    "time": "reached its time limit",
    "lost": "lost contact with swint",
    "runner": "the runner was shut down",
}
MARK = "SWINT_RUNNER_MARK"  # a random value per run, to find what it left behind


def ledger(folder):
    """The calls a gateway wrote down. The last line may be cut off."""
    out = []
    try:
        for line in (folder / "calls.jsonl").read_text().splitlines():
            out.append(json.loads(line))
    except (OSError, ValueError):
        pass
    return out


def _marked(mark):
    """Processes that carry this mark in their environment, also ones that left the group. Linux only; elsewhere none
    are found."""
    want, found = f"{MARK}={mark}".encode(), []
    for p in Path("/proc").glob("[0-9]*/environ"):
        try:
            if want in p.read_bytes().split(b"\0"):
                found.append(int(p.parent.name))
        except (OSError, ValueError):
            continue
    return found


def _signal_all(mark, sig, group=None):
    if group:
        try:
            os.killpg(group, sig)
        except (ProcessLookupError, PermissionError):
            pass
    for pid in _marked(mark):
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass


class Child:
    """A template process. `guard` must be called often: it alone enforces the limits that depend on time."""

    def __init__(
        self,
        listed,
        record,
        start,
        save,
        say=lambda m: None,
        clock=time.monotonic,
        setup=None,
        receipts=None,
        notes=None,
        calls=None,
        stored=None,
    ):
        # (run, event) and (run, call), for swint
        self.notes, self.measured = notes if notes is not None else [], calls if calls is not None else []
        self.gateway, self.claimed, self.warned, self.stored = None, None, set(), stored
        self.spec, self.setup, self.receipts = start["spec"], setup, receipts if receipts is not None else []
        # waits: command id -> the agents that have not read it yet
        self.takes, self.sent, self.wrote, self.batch, self.waits = (), 0, None, None, {}
        self.r, self.listed, self.save, self.say, self.clock = record, listed, save, say, clock
        self.lock, self.alerts, self.decided = threading.RLock(), {}, set()
        self.done, self.refused, self.broken, self.why, self.asked, self.signalled = False, None, None, None, None, 0
        self.out = queue.Queue()
        self.begun = clock()
        self._put(start)

    def start(self, folder):
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(Path.home()),
            "LANG": "C.UTF-8",
            **self.listed.env(),
            MARK: self.r["mark"],
        }
        if self.r["mode"] == "live" and self.setup:
            self.gateway = self.setup.opens(
                self.listed, self.r["usd"], self._booked, lambda: self.stop("spend"), self.stored
            )
        self.stored = None
        if self.gateway:
            env.update(self.gateway.env())
            self.r["reported"] = self.r["measured"] = True
            self.ledger = open(os.open(folder / "calls.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "w")
            self.save(self.r)
            self.gateway.start()
        with open(os.open(folder / "stderr.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "wb") as log:
            self.p = subprocess.Popen(
                self.listed.command,
                cwd=self.listed.cwd or folder,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
                start_new_session=True,
            )
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        threading.Thread(target=self._feed, daemon=True).start()

    # to the process: from a thread of its own, since a process that does not read must not hold up the limits
    def _put(self, line):
        self.out.put(json.dumps(line).encode() + b"\n")

    def _feed(self):
        try:
            while True:
                line = self.out.get()
                if line is None:
                    return self.p.stdin.close()
                self.p.stdin.write(line)
                self.p.stdin.flush()
        except (OSError, ValueError):  # it closed its stdin, or ended
            pass

    def _read(self):
        while True:
            line = self.p.stdout.readline(MAX_LINE + 1)
            if not line:
                return
            with self.lock:
                if self.broken:
                    continue  # read on, so that it is not held up while it ends
                try:
                    _need(line.endswith(b"\n") and len(line) <= MAX_LINE, "a line that is too long or was cut off")
                    try:
                        m = json.loads(line.decode())
                    except (ValueError, RecursionError):
                        raise ValueError("a line that is not JSON") from None
                    _need(isinstance(m, dict), "a line that is not an object")
                    self._take(m)
                except ValueError as e:
                    self._break(f"the program sent {e}")

    def _break(self, why):
        self.broken = why
        self.stop(None)

    def _take(self, m):
        kind, live, running = m.get("type"), self.r["mode"] == "live", self.r["state"] == "running"
        if kind == "ready":
            _need(self.r["state"] == "accepted" and not self.refused, "ready twice")
            takes = m.get("takes", [])
            _need(
                isinstance(takes, list) and len(takes) <= 50 and all(isinstance(t, str) for t in takes),
                "ready with a `takes` that is not a list of names",
            )
            self.takes = tuple(t for t in MESSAGES if t in takes)
            self.r["takes"] = list(self.takes)
            self._state("running")
        elif kind == "refused":
            _need(
                self.r["state"] == "accepted" and isinstance(m.get("why"), str),
                "a refusal too late, or without a reason",
            )
            self.refused = m["why"][:500]
        elif kind == "spend":
            usd = m.get("usd")
            _need(running, "spending before it was ready")
            _need(
                template.is_number(usd) and usd >= 0 and isinstance(m.get("estimate", False), bool),
                "spending without a usable amount",
            )
            _need(live or usd == 0, "spending in a dry run")
            if self.gateway:  # what counts is what the gateway measured; this is only compared with it
                self.claimed = (self.claimed or 0) + usd
            else:
                self.r["reported"] = True
                self._spent(usd, m.get("estimate", False))
        elif kind == "alert":
            actions = m.get("actions")
            _need(
                running
                and isinstance(m.get("id"), str)
                and ULID.fullmatch(m["id"])
                and m["id"] not in self.alerts
                and len(self.alerts) < MAX_ALERTS,
                "an alert without a new id",
            )
            _need(
                isinstance(m.get("agent"), str)
                and 0 < len(m["agent"]) <= 128
                and isinstance(m.get("summary"), str)
                and 0 < len(m["summary"]) <= MAX_SUMMARY,
                "an alert without an agent or a usable summary",
            )
            _need(
                isinstance(actions, list)
                and actions
                and all(isinstance(a, str) and a in ACTIONS for a in actions)
                and len(set(actions)) == len(actions),
                "an alert without usable actions",
            )
            self.alerts[m["id"]] = {
                "agent": m["agent"],
                "actions": actions,
                "shown": shown(m["id"], m["agent"], clean(m["summary"]), actions),
            }
            self.say(f"{self.r['run']}: an alert waits for a decision")
        elif kind in ("delivered", "undelivered"):
            id, agent, why = m.get("command"), m.get("agent"), m.get("why")
            _need(
                isinstance(id, str) and isinstance(agent, str) and agent in self.waits.get(id, ()),
                "word of a message that it was not given, or twice",
            )
            _need(
                kind == "delivered" or isinstance(why, str) and why,
                "a message that was not delivered, without a reason",
            )
            self.waits[id].remove(agent)
            self.receipts.append((self.r["run"], id, kind, why[:500] if kind == "undelivered" else None, agent))
        elif kind == "done":
            _need(running, "done before it was ready")
            self.done = True
        else:
            raise ValueError("a line of a type this runner does not know")

    def _booked(self, call):
        """A call that the gateway measured. Written down first: after a crash the next runner sends it."""
        with self.lock:
            self.ledger.write(json.dumps(call) + "\n")
            self.ledger.flush()
            self.measured.append((self.r["run"], call))
            if self.gateway.dearer:
                self._warn(
                    "dearer",
                    f"A call to {self.gateway.dearer} cost more than the highest price listed for it on this "
                    "machine allows. The cap can be passed by calls under way: correct the prices in the runner's "
                    "config",
                )
            self._spent(call["cost_usd"], call["cost_source"] != "provider")

    def _spent(self, usd, estimate):
        r = self.r
        r["spent"], r["estimated"] = round(r["spent"] + usd, 9), r["estimated"] or estimate
        if r["mode"] != "live":
            return
        by = "measured by swint" if self.gateway else "as the template reports it"
        if r["spent"] >= 0.8 * r["usd"]:
            self._warn("near", f"This run has spent 80% of its cap: ${r['spent']:.4f} of ${r['usd']:g}, {by}")
        if r["spent"] >= r["usd"]:
            self.stop("spend")

    def _warn(self, what, summary):
        """An alert of the runner's own, once. It waits for nobody."""
        if what not in self.warned:
            self.warned.add(what)
            self.notes.append(
                (self.r["run"], {"type": "alert", "severity": "warning", "summary": summary, "by": "swint runner"})
            )

    def decide(self, c):
        a, args = self.alerts.get(c["args"]["alert"]), c["args"]
        with self.lock:
            for bad, why in (
                (self.r["state"] != "running" or self.why or self.broken, "the run is not running"),
                (not a, "no such alert"),
                (args["alert"] in self.decided, "already decided"),
            ):
                if bad:
                    raise Rejected(why, c["id"])
            for bad, why in (
                (args["agent"] != a["agent"], "the alert is about another agent"),
                (args["action"] not in a["actions"], "that action was not offered"),
                (args["shown"] != a["shown"], "what was shown is not what the program reported"),
            ):
                if bad:
                    raise Rejected(why, c["id"])
            self.decided.add(args["alert"])
            self._put(
                {
                    "type": "decision",
                    "command": c["id"],
                    "alert": args["alert"],
                    "action": args["action"],
                    "agent": args["agent"],
                    "text": args["text"],
                    "by": c["by"],
                    "reason": c["reason"],
                }
            )

    def message(self, c):
        """Words of the operator for agents, in their own name or as another agent. Checked against the spec the run was
        started with."""
        op, a = c["op"], c["args"]

        def check(ok, why):
            if not ok:
                raise Rejected(why, c["id"])

        check(op == "inject" or "to" in a, "it does not say for whom")
        with self.lock:
            check(
                self.r["state"] == "running" and not self.why and not self.broken and not self.done,
                "the run is not running",
            )
            check(
                op in self.takes,
                "this template does not take messages"
                if op == "message"
                else "this template does not take messages sent as an agent",
            )
            check(op == "message" or self.setup.inject, "sending as an agent is turned off on this runner")
            try:
                agents = swarm.agents_of(self.spec)
                near = swarm.reach(self.spec, agents) if op == "inject" else {}
            except (ValueError, KeyError, TypeError, AttributeError):
                raise Rejected("the agents of this run cannot be told from its spec", c["id"]) from None
            if op == "inject":
                to, all_ = [a["to"]], [a["from"], a["to"]]
            else:
                to = all_ = (
                    [a["to"]["agent"]]
                    if "agent" in a["to"]
                    else [i for i, x in agents.items() if x["type"] == a["to"]["type"]]
                )
            check(
                to and all(i in agents for i in all_),
                "there is no such agent" if op == "inject" or "agent" in a["to"] else "there is no such type",
            )
            for i in all_:
                check(
                    op in (agents[i].get("operator") or ()),
                    "the design does not let the operator "
                    f"{'write to' if op == 'message' else 'send messages as or to'} {i}",
                )
            check(op == "message" or a["to"] in near[a["from"]], f"{a.get('from')} has no channel to {a['to']}")
            most, gap, now = self.setup.messages["per_run"], self.setup.messages["seconds_between"], self.clock()
            check(
                most is None or self.sent < most, f"more than the {most} messages a run may get from the operator here"
            )
            b, pair = a.get("batch"), (a.get("from"), str(a["to"]))
            if b and self.batch and self.batch["id"] == b:
                check(now - self.batch["since"] <= BATCH_SECONDS, "that batch is over")
                check(self.batch["text"] == a["text"], "a batch has one text")
                check(pair not in self.batch["pairs"], "that edge had this message already")
                check(len(self.batch["pairs"]) < BATCH, f"a batch has at most {BATCH} edges")
                self.batch["pairs"].add(pair)
            else:
                check(self.wrote is None or now - self.wrote >= gap, f"only one message every {gap} seconds here")
                self.batch = {"id": b, "text": a["text"], "pairs": {pair}, "since": now} if b else None
            self.sent, self.wrote, self.waits[c["id"]] = self.sent + 1, now, set(to)
            self.receipts.append((self.r["run"], c["id"], "taken", None))  # before the program can answer
            self._put(
                {
                    "type": "message",
                    "command": c["id"],
                    "from": a["from"] if op == "inject" else None,
                    "to": to,
                    "text": a["text"],
                    "by": c["by"],
                }
            )

    def stop(self, why):
        """Ask it to finish; `guard` follows up. Without a reason (it broke the protocol) it is not asked."""
        with self.lock:
            if self.asked is not None or self.r["state"] in FINAL:
                return
            self.asked, self.why = self.clock() - (0 if why else GRACE), why
            if self.gateway:
                self.gateway.stop()
            if why == "spend":
                self._warn(
                    "cap",
                    f"This run has reached its cap of ${self.r['usd']:g} and is being stopped. Spent: "
                    f"${self.r['spent']:.4f}",
                )
            if why:
                self._put({"type": "stop", "why": why})

    def _state(self, state, why=None):
        self.r.update(state=state, why=why)
        self.save(self.r)

    def guard(self):
        """True once the run is over."""
        now = self.clock()
        with self.lock:
            if self.r["state"] in FINAL:
                return True
            if self.asked is None:
                if self.r["state"] == "accepted" and not self.refused and now - self.begun > READY:
                    self._break("the program was not ready within a minute")
                elif now - self.begun > self.r["minutes"] * 60:
                    self.stop("time")
            if self.asked is not None and now - self.asked >= GRACE + KILL * self.signalled and self.signalled < 2:
                self.signalled += 1
                _signal_all(self.r["mark"], signal.SIGTERM if self.signalled == 1 else signal.SIGKILL, self.p.pid)
        if not self._ended():
            return False
        # all that it left running. Until wait() its process number cannot belong to another program
        _signal_all(self.r["mark"], signal.SIGKILL, self.p.pid)
        code = self.p.wait()
        self.reader.join(5)
        self.out.put(None)
        if self.gateway:
            self.gateway.close()
        with self.lock:
            if self.gateway:
                self.ledger.close()
                off = abs((self.claimed or 0) - self.r["spent"])
                if self.claimed is not None and off > max(0.01, 0.05 * self.r["spent"]):
                    self._warn(
                        "differs",
                        f"The template reports ${self.claimed:.4f}, but swint measured ${self.r['spent']:.4f}. "
                        + (
                            "Some calls may have gone around the gateway"
                            if self.claimed > self.r["spent"]
                            else "The template leaves some calls out"
                        ),
                    )
            for id, left in self.waits.items():  # before the state: with it, the key for these ends
                self.receipts += [
                    (self.r["run"], id, "undelivered", "the run ended first", agent) for agent in sorted(left)
                ]
            self.waits = {}
            if self.broken:
                self._state("failed", self.broken)
            elif self.refused and not self.why:
                self._state("refused", self.refused)
            elif self.why:
                self._state("stopped", WHY[self.why])
            elif self.done and code == 0:
                self._state("finished")
            else:
                self._state(
                    "failed",
                    f"the program ended with {'signal' if code < 0 else 'code'} {abs(code)}"
                    + ("" if self.done else " before it was done"),
                )
        return True

    def _ended(self):
        if not hasattr(os, "waitid"):
            return self.p.poll() is not None
        try:
            return os.waitid(os.P_PID, self.p.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        except ChildProcessError:
            return True
