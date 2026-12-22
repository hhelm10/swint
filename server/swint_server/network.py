"""Who reached whom: the edges of a swarm, from what its runs sent and said. Nothing here reads the database.

An edge is `observed` when the sender's own tool call shows it. A prompt that only says who it is from is `inferred`:
anyone can type a name. If a name fits two runs, no edge is drawn."""

import re
from collections import Counter, defaultdict
from datetime import timedelta

SHOWN = 20  # evidence kept for each edge
EARLY, LATE = timedelta(seconds=60), timedelta(minutes=30)  # clocks differ, and a prompt waits while the agent is busy
CLAIM = re.compile(r"\s*(?:<pasted_content[^>\n]{0,80}>\s*)*([^\n:<>]{1,100}):(?:\s|$)")
NOISE = (
    "<task-notification",
    "[Image:",
    "[Request interrupted",
    "<command-",
    "<local-command",
    # written by the harness; the last two begin a summary
    "This session is being continued from a previous conversation",
    "<artifact-content-authored-by-others",
)


class Places:
    """Which run a host and a tmux session name lead to."""

    def __init__(self, runs):
        self.runs = []
        for r in runs:
            cfg = r["config"] if isinstance(r["config"], dict) else {}
            reach = cfg.get("reach") if isinstance(cfg.get("reach"), dict) else {}
            addresses = reach.get("addresses") if isinstance(reach.get("addresses"), list) else []
            hosts = {h.lower() for h in (cfg.get("host"), *addresses[:20]) if isinstance(h, str) and h}
            tmux = reach.get("tmux")
            seen = max(t for t in (r["started_at"], r["last_event_at"], r["last_heartbeat_at"]) if t)
            self.runs.append(
                (r["id"], hosts, tmux if isinstance(tmux, str) and tmux else r["name"], r["started_at"], seen)
            )
        self.hosts = {r[0]: r[1] for r in self.runs}

    def find(self, sender, host, session, ts):
        hosts = {host.lower()} if host else self.hosts.get(sender, set())
        fit = [r for r in self.runs if r[1] & hosts and (session is None or r[2] == session)]
        if len(fit) > 1:  # the same place used again by a later run: whichever was there then
            fit = [r for r in fit if r[3] - EARLY <= ts <= r[4] + EARLY]
        return fit[0][0] if len(fit) == 1 else None


def network(runs, agents, sent, prompts, spawns, exact=(), written=(), joined=()):
    """(edges, how many uses and prompts could not be placed, the places that fit no run). Nodes are "operator"
    or "<run>|<agent>"."""
    places, known, main, out = Places(runs), {(a["run_id"], a["id"]) for a in agents}, {}, {}
    for a in sorted(agents, key=lambda a: (a["parent_id"] is not None, a["first_seen"])):
        main.setdefault(a["run_id"], a["id"])
    node = lambda run, agent=None: f"{run}|{agent if (run, agent) in known else main.get(run, 'main')}"

    def add(a, b, kind, basis, ts, evidence, failed=False):
        e = out.setdefault(
            (a, b, kind, basis),
            {
                "from": a,
                "to": b,
                "kind": kind,
                "basis": basis,
                "count": 0,
                "failed": 0,
                "received": 0,
                "injected": 0,
                "first": ts,
                "last": ts,
                "evidence": [],
            },
        )
        e["count"] += 1
        e["failed"] += failed
        e["first"], e["last"] = min(e["first"], ts), max(e["last"], ts)
        e["evidence"].append({"ts": ts, **evidence})
        return e

    lost, nowhere, waiting = Counter(), Counter(), defaultdict(list)
    for s in sorted(sent, key=lambda s: s["ts"]):
        to = places.find(s["run_id"], s["host"], s["session"], s["ts"])
        if to is None:
            lost["places"] += 1
            nowhere[s["host"], s["session"]] += 1
        elif to != s["run_id"]:
            seen = {"run": s["run_id"], "event": s["evidence"], "via": s["via"], "failed": s["failed"]}
            e = add(node(s["run_id"], s["agent_id"]), node(to), s["kind"], "observed", s["ts"], seen, s["failed"])
            if s["kind"] == "messages" and not s["failed"]:
                waiting[s["run_id"], to].append((s["ts"], e, e["evidence"][-1]))
    names = defaultdict(set)
    for r in runs:
        if r["name"]:
            names[r["name"].strip().casefold()].add(r["id"])
    for p in sorted(prompts, key=lambda p: p["ts"]):
        # another session, by the name it gave itself; otherwise somebody at the terminal
        text, peer = p["text"] or "", p.get("peer")
        if text.lstrip().startswith(NOISE):
            continue
        m, seen = CLAIM.match(text), {"run": p["run_id"], "event": p["id"], "via": "prompt", "failed": False}
        claim = peer or (m and m[1])
        senders = names.get(claim.strip().casefold(), set()) - {p["run_id"]} if claim else set()
        if not senders and peer:
            lost["prompts"] += 1  # a session that is not in this swarm, so not the operator either
            continue
        if not senders:
            add("operator", node(p["run_id"], p["agent_id"]), "messages", "inferred", p["ts"], seen)
            continue
        fit = [(w, s) for s in senders for w in waiting[s, p["run_id"]] if w[0] - EARLY <= p["ts"] <= w[0] + LATE]
        if fit:
            w, s = max(fit, key=lambda f: f[0][0])
            waiting[s, p["run_id"]].remove(w)
            w[1]["received"] += 1
            w[2]["receipt"] = p["id"]
            w[2]["receipt_run"] = p["run_id"]
        elif len(senders) == 1:
            add(node(*senders), node(p["run_id"], p["agent_id"]), "messages", "inferred", p["ts"], seen)
        else:
            lost["prompts"] += 1
    for a in agents:
        if a["parent_id"] and a["parent_id"] != a["id"]:
            add(
                node(a["run_id"], a["parent_id"]),
                node(a["run_id"], a["id"]),
                "delegates",
                "observed",
                a["first_seen"],
                {
                    "run": a["run_id"],
                    "event": spawns.get((a["run_id"], a["spawned_by"])),
                    "via": "subagent",
                    "failed": False,
                },
            )
    for x in sorted(exact, key=lambda x: x["ts"]):
        if not {(x["run_id"], x["from_agent"]), (x["run_id"], x["to_agent"])} <= known:
            lost["agents"] += 1  # an exact edge is never put down to another agent
            continue
        seen = {
            "run": x["run_id"],
            "event": x["evidence"],
            "via": "broker",
            "failed": x["refused"] is not None,
            "refused": x["refused"],
        }
        if x["store"]:
            seen.update(store=x["store"], key=x["key"], version=x["version"])
        if x["receipt"]:
            seen.update(receipt=x["receipt"], receipt_run=x["run_id"])
        e = add(
            f"{x['run_id']}|{x['from_agent']}",
            f"{x['run_id']}|{x['to_agent']}",
            x["kind"],
            "exact",
            x["ts"],
            seen,
            seen["failed"],
        )
        e["received"] += x["receipt"] is not None
        if x["command"]:
            e["injected"] += 1  # sent by a person in the name of `from`, who never wrote it
            e["evidence"][-1].update(via="operator", command=x["command"])
    here = {r["id"] for r in runs}
    # between two watched sessions that a person connected; each is its run's main agent
    for m in sorted(written, key=lambda m: m["ts"]):
        if {m["from_run"], m["to_run"]} <= here:
            bad = m["status"] in ("rejected", "undelivered")
            e = add(
                node(m["from_run"]),
                node(m["to_run"]),
                "messages",
                "exact",
                m["ts"],
                {
                    "run": m["from_run"],
                    "event": m["id"],
                    "via": "connection",
                    "status": m["status"],
                    "failed": bad,
                    "refused": (m["reason"] or m["status"]) if bad else None,
                    **({"receipt": m["receipt"], "receipt_run": m["to_run"]} if m["receipt"] else {}),
                },
                bad,
            )
            e["received"] += m["status"] == "delivered"
    for x in joined:
        # what never left its sender has no message of its own: only how many, why, and when the last
        for a, b in ((x["a"], x["b"]), (x["b"], x["a"])):
            if a["refused"]["count"] and {a["run"], b["run"]} <= here:
                why = a["refused"]
                e = add(
                    node(a["run"]),
                    node(b["run"]),
                    "messages",
                    "exact",
                    why["last"],
                    {
                        "run": a["run"],
                        "event": None,
                        "via": "connection",
                        "failed": True,
                        "refused": why["why"],
                        "times": why["count"],
                    },
                    True,
                )
                e["count"] += why["count"] - 1
                e["failed"] += why["count"] - 1
    for e in out.values():
        e["evidence"].sort(key=lambda v: v["ts"])
        e["evidence"] = e["evidence"][: -SHOWN - 1 : -1]
    return (
        sorted(out.values(), key=lambda e: (e["last"], e["from"], e["to"]), reverse=True),
        lost,
        [{"host": h, "session": n, "count": k} for (h, n), k in nowhere.most_common(SHOWN)],
    )
