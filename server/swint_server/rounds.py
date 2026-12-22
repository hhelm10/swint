"""A swarm whose agents work in rounds, round by round: what each agent produced, how it was judged, where it was
and what changed.

A round is whatever number the runs' `output` events carry as `round`. Another event belongs to the round it names,
or else to the one that had begun when it was sent. Positions are only ever the sender's own numbers: nothing here
works one out from text. Those of different spaces have nothing to do with each other, so they are never put on one
map."""

import math
from bisect import bisect_right
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from . import behavior as counts_of
from . import db
from .auth import Ctx, need, project_of
from .body import Shallow
from .findings import SEVERITIES, text, words
from .swarms import RUNS

router = APIRouter(route_class=Shallow)
# most rounds, rows of one kind, uses of tools or stores, metrics or verdict names
MOST, ROWS, USES, NAMES = 2000, 30_000, 5000, 40
NUMBER = "e.payload->>'round' ~ '^[0-9]{1,6}$'"
ABOUT = ("agreement", "texts", "without_match", "shown")
# most maps, and their descriptions that are read; the name of a map without one
SPACES, FRAMES, PLAIN = 8, 400, "default"

# How an answer ended: what the provider said. Without that, a cut is inferred from the limit of the call, or from 4,096
# tokens to the dot, which was swint's own limit before calls said theirs.
# A watched Claude Code session calls the reason `stop_reason`. Where a call has both, `finish_reason` counts.
WHY = """case when jsonb_typeof(e.payload->'finish_reason') = 'string' then e.payload->>'finish_reason'
              when jsonb_typeof(e.payload->'stop_reason') = 'string' then e.payload->>'stop_reason' end"""
CUT = f"lower({WHY}) in ('length', 'max_tokens')"  # each provider's own word is passed on
SAID = f"({WHY}) is not null"
count = lambda field: (
    f"case when jsonb_typeof(e.payload->'{field}') = 'number' then (e.payload->>'{field}')::numeric end"
)
GUESS = f"""not ({SAID}) and {count("output_tokens")} >= coalesce({count("max_output_tokens")}, 4096)
            and ({count("max_output_tokens")} > 0 or {count("output_tokens")} = 4096)"""

# A short text that says its author does nothing. A list of words, not a judgement: English only, and chosen while
# reading one run, in which it found 102 of 109 such texts. That is a best case. In 1,585 short texts of another swarm
# it fired 3 times, rightly where they were read; what it misses there is not known. "Standing by" and "holding" are
# left out on purpose: agents also say them while they work.
IDLE = (
    r"\yno (new |further )?(action|output|activity)\y|\ynothing (further|new|changed|to (do|report|add))\y"
    r"|\y(remain|am|is)s? (ceased|stopped|idle|silent)\y|\yceased\y|\yidle\y"
)
WORDS, BEGIN = 150, 200  # only texts of so many words, and only their first characters
# of a turn; a cut off one is empty too, and UNKNOWN: the text is not stored, so EMPTY and NOTHING are not known
CUT_OFF, EMPTY, NOTHING, UNKNOWN = 1, 2, 4, 8
FLAGS = rf"""case when e.payload->'cut_off' = 'true'::jsonb then {CUT_OFF + EMPTY}
                 when jsonb_typeof(e.payload->'text') = 'string' then case when e.payload->>'text' !~ '\S' then {EMPTY}
                      when left(btrim(e.payload->>'text'), {BEGIN}) ~* '{IDLE}'
                           and cardinality(regexp_split_to_array(btrim(e.payload->>'text'), '\s+')) <= {WORDS}
                           then {NOTHING}
                      else 0 end
                 when e.payload->'text'->'chars' = '0'::jsonb then {EMPTY}
                 else {UNKNOWN} end"""


def place(v):
    """One to three finite numbers, or None."""
    ok = (
        isinstance(v, list)
        and 1 <= len(v) <= 3
        and all(
            isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and abs(x) < 1e12 for x in v
        )
    )
    return [float(f"{x:.5g}") for x in v] if ok else None


def number(v):
    return (
        float(v)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and abs(v) < 1e12
        else None
    )


@router.get("/v1/swarm/rounds")
def rounds(
    id: str = Query(min_length=1, max_length=200),
    project: Optional[str] = None,
    behavior: bool = False,
    ctx: Ctx = Depends(need("read")),
):
    """Everything a monitor draws of a swarm that works in rounds. `rounds` is empty for one that does not, which still
    has its `tools` and `stores`. `k` is an index into it. With `behavior`, also what behavior.py counts, by round."""
    pid = project_of(ctx, project)
    if "\x00" in id:
        raise HTTPException(404, "no such swarm")
    with db.tenant(ctx.org_id) as c:
        if not c.execute("select 1 from swarms where project_id = %s and id = %s", (pid, id)).fetchone():
            raise HTTPException(404, "no such swarm")
        ids = [
            r["id"]
            for r in c.execute(
                """select id from runs where project_id = %s and swarm = %s
                                             order by coalesce(last_event_at, started_at) desc, id limit %s""",
                (pid, id, RUNS),
            ).fetchall()
        ]
        mine = "from events e where e.project_id = %s and e.run_id = any(%s) and e.kind = "
        rows = lambda what, kind, more="", most=ROWS: c.execute(
            f"select e.run_id, e.seq, e.ts, {what} {mine} '{kind}' {more} order by e.ts desc, e.seq desc limit %s",
            (pid, ids, most + 1),
        ).fetchall()
        own = text("round", 6)
        out = rows(
            f"e.agent_id as about, {own} as round, {text('title', 200)} as title, {FLAGS} as flags",
            "output",
            f"and {NUMBER} and e.agent_id is not null",
        )
        tools = c.execute(
            f"""select e.run_id, e.agent_id as about, {text("tool", 100)} as name, count(*) as n {mine} 'tool_call'
                and e.agent_id is not null group by 1, 2, 3 order by 4 desc limit %s""",
            (pid, ids, USES),
        ).fetchall()
        stores = c.execute(
            f"""select e.run_id, case when e.kind = 'memory_write' then coalesce({text("author", 200)}, e.agent_id)
                               else e.agent_id end as about, {text("store", 100)} as name,
                                      count(*) filter (where e.kind = 'observation') as read,
                                          count(*) filter (where e.kind = 'memory_write') as wrote
                               from events e where e.project_id = %s and e.run_id = any(%s)
                                   and (e.kind = 'memory_write'
                                   or (e.kind = 'observation' and e.payload->>'op' = 'memory_read'))
                               and e.payload ? 'store' group by 1, 2, 3 order by 4 desc limit %s""",
            (pid, ids, USES),
        ).fetchall()
        node = lambda r: f"{r['run_id']}|{r['about']}"
        known = lambda r: node(r) if r["about"] else None
        used = {
            "tools": [{"node": node(r), "name": r["name"], "n": r["n"]} for r in tools if r["name"]],
            "stores": [{"node": known(r), "name": r["name"], "read": r["read"], "wrote": r["wrote"]} for r in stores],
        }
        if not out:
            # activity has it, by time
            return {
                "rounds": [],
                "agents": [],
                "counts": [],
                "links": [],
                "spaces": [],
                "verdicts": [],
                "axes": [],
                "unplaced": 0,
                "states": [],
                "alerts": [],
                "actions": [],
                "metrics": [],
                **used,
                "more": False,
                **({"behavior": None, "behavior_reason": "no rounds"} if behavior else {}),
            }
        note = f"{text('about', 200)} as about, {own} as round"
        judged = rows(f"{note}, {text('verdict', 100)} as verdict", "annotation", "and e.payload->>'type' = 'verdict'")
        raised = rows(
            f"{note}, {text('severity', 20)} as severity, e.payload->'plugins' as plugins",
            "annotation",
            "and e.payload->>'type' = 'alert'",
        )
        seen = rows(
            f"{note}, e.payload->'position' as position, {text('space', 200)} as space",
            "observation",
            "and e.payload ? 'about' and e.payload->>'feature' = 'position'",
        )
        frames = rows(
            f"{text('space', 200)} as space, e.payload->'axes' as axes, "
            + ", ".join(f"e.payload->'{x}' as {x}" for x in ABOUT),
            "observation",
            "and e.payload->>'feature' = 'position-frame'",
            FRAMES,
        )
        calls = rows(
            f"{own} as round, coalesce({CUT}, false) as cut, coalesce({GUESS}, false) as guess",
            "model_call",
            "and e.agent_id is not null",
        )
        # what agents sent to each other: not what a person sent, in whose name ever, and not what the broker refused
        sent = rows(
            f"{own} as round",
            "message",
            "and e.agent_id is not null and coalesce(e.refs->>'to', e.payload->>'to') is not null "
            "and not e.payload ?| array['command', 'refused']",
        )
        states = rows(
            f"e.agent_id as about, {own} as round, {text('state', 100)} as state, {text('angle', 400)} as text",
            "state",
            "and e.agent_id is not null",
        )
        acts = rows(f"{text('target', 200)} as about, {own} as round, {text('op', 100)} as op", "action_receipt")
        values = rows(
            f"{own} as round, {text('name', 100)} as name, e.payload->'value' as value",
            "metric",
            "and jsonb_typeof(e.payload->'value') = 'number'",
        )
        # each message along a channel, as the broker reported it, with the round its event names
        along = c.execute(
            """select x.run_id, x.ts, x.from_agent as a, x.to_agent as b, x.command is not null as injected,
                               left(e.payload->>'round', 6) as round from exact_edges x
                               left join events e on e.project_id = x.project_id and e.id = x.evidence
                                   and e.run_id = x.run_id
                               where x.project_id = %s and x.run_id = any(%s) and x.kind = 'messages'
                                   order by x.ts desc, x.id limit %s""",
            (pid, ids, ROWS + 1),
        ).fetchall()
        if behavior:  # before the lists below are cut, so it needs its own index of rounds
            named = sorted({int(r["round"]) for r in out})[-MOST:]
            used |= counts_of.since(
                counts_of.answer(c, pid, ids, lambda run, n, t: named.index(n) if n in named else None), 0
            )
    lists = [out, judged, raised, seen, states, acts, values, calls, sent, along]
    more = any(len(L) > ROWS for L in lists)
    # oldest first
    out, judged, raised, seen, states, acts, values, calls, sent, along = (L[:ROWS][::-1] for L in lists)

    began = {}  # when each round of each run began
    for r in out:
        began.setdefault(r["run_id"], {}).setdefault(int(r["round"]), r["ts"])
    numbers = sorted({n for b in began.values() for n in b})
    more, numbers = more or len(numbers) > MOST, numbers[-MOST:]
    index = {n: k for k, n in enumerate(numbers)}
    clock = {run: (sorted(b.values()), sorted(b)) for run, b in began.items()}

    def k(r):
        """The round an event belongs to. One sent before the first round counts to the first."""
        if r["round"] and r["round"].isdigit() and int(r["round"]) in index:
            return index[int(r["round"])]
        times, named = clock.get(r["run_id"], ((), ()))
        return index.get(named[max(0, bisect_right(times, r["ts"]) - 1)]) if named else None

    agents, names, spaces, unplaced = {}, [], {}, 0
    for r in out:
        if (at := k(r)) is not None:
            # the last output of a round stands for it
            agents.setdefault(node(r), {"turns": {}, "placed": {}})["turns"][at] = [
                at,
                r["title"],
                r["seq"],
                None,
                None,
                r["flags"],
            ]
    for r in judged:
        a, at = agents.get(node(r)), k(r)
        if r["verdict"] and r["verdict"] not in names and len(names) < NAMES:
            names.append(r["verdict"])
        if a and at in a["turns"] and r["verdict"] in names:
            a["turns"][at][3:5] = [names.index(r["verdict"]), r["seq"]]
    for r in seen:
        a, at, p = agents.get(node(r)), k(r), place(r["position"])
        if not a or at is None or not p:
            unplaced += 1
        elif (space := r["space"] or PLAIN) in spaces or len(spaces) < SPACES:
            spaces.setdefault(space, set()).add(r["run_id"])
            a["placed"].setdefault(space, {})[at] = [at, *p]
        else:
            more = True
    # what the latest description of each space says (`frames` is newest first)
    about = lambda s: next((f for f in frames if (f["space"] or PLAIN) == s and f["run_id"] in spaces[s]), {})
    maps = [
        {
            "id": s,
            "axes": next(
                (
                    x
                    for f in frames
                    if (f["space"] or PLAIN) == s and f["run_id"] in spaces[s] and (x := words(f["axes"], 3))
                ),
                [],
            ),
            **{x: number(about(s).get(x)) for x in ABOUT},
        }
        for s in spaces
    ]
    # `positions` and `axes` are of one space, for a reader that knows no others: the one that came last
    one = maps[-1]["id"] if maps else None
    counts = [[i, 0, 0, 0, 0] for i in range(len(numbers))] if calls or sent else []
    for r in calls:
        if (at := k(r)) is not None:
            counts[at][1:] = [
                counts[at][1] + 1,
                counts[at][2] + (r["cut"] or r["guess"]),
                counts[at][3],
                counts[at][4] + r["guess"],
            ]
    for r in sent:
        if (at := k(r)) is not None:
            counts[at][3] += 1
    links = {}
    for r in along:
        if (at := k(r)) is not None:
            way = at, f"{r['run_id']}|{r['a']}", f"{r['run_id']}|{r['b']}"
            n, injected = links.get(way, (0, 0))
            links[way] = n + 1, injected + r["injected"]  # injected: sent by a person in the name of the first agent
    lines = {}
    for r in values:
        if (
            (at := k(r)) is not None
            and r["name"]
            and abs(r["value"]) < 1e300
            and ((r["run_id"], r["name"]) in lines or len(lines) < NAMES)
        ):
            lines.setdefault((r["run_id"], r["name"]), {})[at] = float(r["value"])
    return {
        "rounds": [{"round": n, "start": min(b[n] for b in began.values() if n in b)} for n in numbers],
        "agents": [
            {
                "node": a,
                "turns": [*v["turns"].values()],
                "positions": [*v["placed"].get(one, {}).values()],
                "placed": {s: [*p.values()] for s, p in v["placed"].items()},
            }
            for a, v in agents.items()
        ],
        "counts": counts,
        "links": [[*way, *n] for way, n in links.items()],
        "spaces": maps,
        "verdicts": names,
        "axes": maps[-1]["axes"] if maps else [],
        "unplaced": unplaced,
        "states": [
            {"node": node(r), "k": k(r), "seq": r["seq"], "state": r["state"], "text": r["text"]}
            for r in states
            if r["state"]
        ],
        "alerts": [
            {
                "run_id": r["run_id"],
                "seq": r["seq"],
                "node": known(r),
                "k": k(r),
                "severity": r["severity"] if r["severity"] in SEVERITIES else None,
                "plugins": words(r["plugins"]),
            }
            for r in raised
        ],
        "actions": [{"run_id": r["run_id"], "seq": r["seq"], "node": known(r), "k": k(r), "op": r["op"]} for r in acts],
        "metrics": [{"run_id": run, "name": n, "points": sorted(p.items())} for (run, n), p in lines.items()],
        **used,
        "more": more,
    }
