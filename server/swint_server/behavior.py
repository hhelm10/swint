"""What agents did, counted from their events: turns without output, answers cut off, the same text again, failed calls
not tried again, silence.

The counts say what happened and not whether it was bad, and nothing here judges or compares. What a text is about
plays no part. A count that a source can't give is null and named in `not_reported`, never 0. The definitions are
in docs/swarms.md."""

import threading
import time
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime, timezone

from psycopg.errors import QueryCanceled


# seconds; a silence is longer than this share of the agent's own earlier gaps, once there are so many; words of a text
# that is compared
QUIET, SHARE, GAPS, WORDS = 600, 0.95, 20, 8
# most events read (the newest; about 6 seconds on 2 CPUs), characters of a text that are compared along with its
# length, turns sent
EVENTS, CHARS, TURNS = 100_000, 1000, 20_000
LIMIT = 15  # seconds that the database may take for all of a count
NO_OUTPUT, CUT, INFERRED, SAME, FORM, LEFT, SILENT = 1, 2, 4, 8, 16, 32, 64
NAMES = ("no_output", "cut_off", "same_text", "same_form", "not_retried", "silent")
# sources that may leave out messages their agents sent, so a turn can only seem to have no output
HIDES = ("openclaw",)
SHELLS = ("bash", "exec", "shell", "sh", "powershell")  # for these the first word of the command counts as the tool

# to this agent, where other messages are from it
GIVEN = "kind = 'message' and (payload ?| array['from', 'sender', 'injected'])"
NEEDED = """(kind in ('output', 'message', 'model_call', 'tool_call', 'tool_result', 'memory_write')
             or (kind = 'annotation' and payload->>'type' in ('goal', 'pause')))"""


def turns_query(cut, guess, said):
    """The SQL that sums up each turn of each agent: what it did, whether it was cut off, and its silences."""
    return f"""
with e as materialized (
    -- only what the counts need. jsonb_to_record unpacks a payload once, not again for every field
    select run_id, agent_id, seq, ts, kind, given, wrote,
        case when x.round ~ '^[0-9]{{1,6}}$' then x.round::int end as round, titled,
           case when kind = 'annotation' and x.type = 'goal' then md5(coalesce(x.goal, x.text #>> '{{}}',
               '')) end as goal,
           case when kind = 'annotation' and x.type = 'pause'
               and jsonb_typeof(x.seconds) = 'number' then least(86400, greatest(0, x.seconds::numeric))::float8
               else 0 end as pause,
           case when kind = 'model_call' then coalesce({cut}, false) end as cut,
               case when kind = 'model_call' then coalesce({guess}, false) end as guess,
           case when kind = 'model_call' then {said}
               or jsonb_typeof(payload->'max_output_tokens') = 'number' end as tells,
           case when kind = 'model_call' then lower(coalesce(payload->>'finish_reason',
               payload->>'stop_reason')) in ('stop', 'end_turn', 'length', 'max_tokens', 'stop_sequence') end as ended,
           case when kind in ('tool_call', 'tool_result') then md5(x.call_id) end as call, kind = 'tool_result'
               and x.is_error = 'true'::jsonb as failed,
           case when kind = 'tool_call' then md5(case when lower(x.tool) <> all(%(shells)s) then x.tool
                when jsonb_typeof(x.input->'command') = 'string' then x.tool || ' ' ||
                    coalesce(substring(x.input->>'command' from '^\\s*(\\S{{1,100}})'), '') end) end as tool,
           string is not null as readable, case when string is not null then string ~ '\\S'
               when x.text ? 'chars' then x.text->'chars' <> '0'::jsonb
               else coalesce(x.text ? 'length', false) end as filled,
           case when long then md5(w) || size end as text,
               case when long then md5(translate(w, '0123456789', '##########')) || size end as form
    from (select e.*, {GIVEN} as given, kind = 'output' or kind = 'message' and not ({GIVEN}) as wrote,
        case when kind = 'output' then payload ? 'title' end as titled from events e
          where e.project_id = %(pid)s and e.run_id = any(%(ids)s) and agent_id is not null
              and (%(cut)s::timestamptz is null or ts > %(cut)s) and {NEEDED} offset 0) e
    cross join lateral jsonb_to_record(payload) as x(text jsonb, round text, type text, goal text, seconds jsonb,
        call_id text, is_error jsonb, tool text, input jsonb)
    cross join lateral (select case when wrote
        and jsonb_typeof(x.text) = 'string' then x.text #>> '{{}}' end as string offset 0) y
    cross join lateral (select btrim(regexp_replace(lower(left(string, %(chars)s)), '\\s+', ' ', 'g')) as w,
        greatest(length(string), %(chars)s) as size offset 0) z
    cross join lateral (select length(w) - length(replace(w, ' ', '')) >= {WORDS - 1} as long offset 0) v),
words as materialized (
    -- the few rows with a goal or a text have their own passes, so that the many others need only one order
    select seq, goal is not null and goal is distinct from lag(goal) over (partition by run_id, agent_id, goal is null
        order by ts, seq) as new_goal,
           text is not null and row_number() over (partition by run_id, agent_id, text order by ts, seq) > 1 as same,
               form is not null and row_number() over (partition by run_id, agent_id, form
               order by ts, seq) > 1 as alike
    from e where goal is not null or text is not null),
p as (select e.*, w.new_goal, w.same, w.alike, r.run_id is not null as rounds, lag(kind) over o as before,
    lag(titled) over o as before_titled, lag(ended) over o as before_ended
      from e left join words w using (seq)
          left join (select distinct run_id from e where round is not null and kind = 'output') r
          on r.run_id = e.run_id window o as (partition by e.run_id, e.agent_id order by e.ts, e.seq)),
s as materialized (
    select run_id, agent_id, seq, ts, kind, wrote, pause, cut, guess, tells, failed, call, tool, readable, filled,
        same, alike, rounds,          -- by rounds where there are any, else by what the agent was given to do
           case when rounds then coalesce(max(round) over o, -1)
               else sum(case when before is null or new_goal or before_titled
               or (given and (before = 'output' or before_ended)) then 1 else 0 end) over o end as turn
    from p window o as (partition by run_id, agent_id order by ts, seq)),
again as materialized (                                   -- the last call of each tool in a turn
    select run_id, agent_id, turn, tool, (array_agg(array[date_part('epoch', ts)::numeric, seq]
        order by ts desc, seq desc))[1:1] as last from s where tool is not null group by 1, 2, 3, 4),
bad as materialized (
    select f.run_id, f.agent_id, f.turn, count(*) filter (where c.tool is not null
        and a.last <= array[array[date_part('epoch', f.ts)::numeric, f.seq]]) as dropped,
        count(*) filter (where c.tool is null) as unknown
    from s f join s c on c.run_id = f.run_id and c.agent_id = f.agent_id and c.call = f.call and c.kind = 'tool_call'
    left join again a on a.run_id = f.run_id and a.agent_id = f.agent_id and a.turn = f.turn and a.tool = c.tool
        where f.failed group by 1, 2, 3),
g as (select s.*, max(ts) filter (where wrote) over (partition by run_id, agent_id, turn) as last_text,
    lag(date_part('epoch', ts) + pause) over (partition by run_id, agent_id, turn order by ts, seq) as free from s),
h as (select g.*, case when ts <= last_text and kind <> 'tool_result' then date_part('epoch', ts) - free end as gap
    from g),          -- a wait for a tool, or for a person to allow it, is no silence. Null for the first of a turn
u as (select run_id, agent_id, turn, bool_or(rounds) as rounds, min(seq) as seq, min(ts) as began,
    max(last_text) as last_text,
             bool_or((wrote and filled) or kind in ('tool_call', 'memory_write')) as did, bool_or(cut or guess) as cut,
                 bool_or(guess) as guess, bool_or(tells or guess) as tells,
             bool_or(same) as same, bool_or(alike) as alike, bool_or(wrote and readable) as texts,
                 bool_or(tool is not null) as tools,
             count(gap) as gaps, array_agg(array[date_part('epoch', ts) - gap, date_part('epoch', ts)]
                 order by ts) filter (where gap > {QUIET}) as long
      from h group by 1, 2, 3)
select u.*, coalesce(bad.dropped, 0) as dropped, coalesce(bad.unknown, 0) as unknown from u
    left join bad using (run_id, agent_id, turn)"""


# a count is heavy: one at a time in this process, so that it can't take the connections and the CPU that others need
one = threading.Lock()


class Timed:
    """Runs queries that together may take `seconds`, then raises QueryCanceled."""

    def __init__(self, c, seconds):
        self.c, self.end = c, time.monotonic() + seconds

    def execute(self, query, params=None):
        left = int((self.end - time.monotonic()) * 1000)
        if left < 1:
            raise QueryCanceled("no time left")
        self.c.execute("select set_config('statement_timeout', %s, true)", (str(left),))
        return self.c.execute(query, params)


def answer(c, pid, ids, place):
    """The two fields of an answer: the counts, or null and why. It never waits for another count, and the caller's
    transaction goes on whatever happens. The steps are still to go through `since`."""
    if not one.acquire(blocking=False):
        return {"behavior": None, "behavior_reason": "busy"}
    try:
        before = c.execute("select current_setting('statement_timeout') as t").fetchone()["t"]
        with c.transaction():  # a savepoint
            found = count(Timed(c, LIMIT), pid, ids, place)
            c.execute("select set_config('statement_timeout', %s, true)", (before,))
        return {"behavior": found, "behavior_reason": None}
    except QueryCanceled:
        return {"behavior": None, "behavior_reason": "timeout"}
    finally:
        one.release()


def count(c, pid, ids, place):
    """`place` gives the step or the round that a turn belongs to, from its run, its number and the time it began,
    or None."""
    from .rounds import CUT as why, GUESS, SAID

    about = {
        r["id"]: r
        for r in c.execute(
            "select id, status, config->>'kind' as kind from runs where project_id = %s and id = any(%s)", (pid, ids)
        ).fetchall()
    }
    ids = [i for i in ids if i in about and about[i]["kind"] != "monitor"]
    harness = {
        (r["run_id"], r["id"]): r["harness"]
        for r in c.execute(
            "select run_id, id, harness from agents where project_id = %s and run_id = any(%s)", (pid, ids)
        ).fetchall()
    }
    older = c.execute(
        f"""select ts from events where project_id = %s and run_id = any(%s) and agent_id is not null and {NEEDED}
            order by ts desc offset %s limit 1""",
        (pid, ids, EVENTS),
    ).fetchone()
    rows = c.execute(
        turns_query(why, GUESS, SAID),
        {"pid": pid, "ids": ids, "shells": list(SHELLS), "chars": CHARS, "cut": older and older["ts"]},
    ).fetchall()
    # from when an agent had finished until it did something again or was woken, and the rounds in which one said so
    # itself
    away, said = defaultdict(list), set()
    for r in c.execute(
        """with f as materialized (select run_id, agent_id, ts, payload->>'by' as by,
                          case when payload->>'round' ~ '^[0-9]{1,6}$' then (payload->>'round')::int end as round
                                                  from events where project_id = %(pid)s and run_id = any(%(ids)s)
                                                      and agent_id is not null and kind = 'state'
                                                      and payload->>'state' in ('finished', 'failed', 'stopped'))
                          select f.run_id, f.agent_id, f.by, f.round, date_part('epoch', f.ts) as s,
                              date_part('epoch', n.ts) as e
                          from f left join lateral (select ts from events e where e.project_id = %(pid)s
                              and e.run_id = f.run_id and e.agent_id = f.agent_id
                              and e.ts > f.ts          -- one step in an index
                                                    and (kind <> 'state'
                                                        or payload->>'state' in ('running', 'finished', 'failed',
                                                        'stopped')) order by ts limit 1) n on true order by f.ts""",
        {"pid": pid, "ids": ids},
    ):
        L, e = away[r["run_id"], r["agent_id"]], r["e"] or float("inf")
        if L and r["s"] <= L[-1][1]:  # it said so again
            L[-1] = L[-1][0], max(e, L[-1][1])
        else:
            L.append((r["s"], e))
        if r["by"] == "agent":
            said.add((r["run_id"], r["agent_id"], r["round"]))
    start = {}
    for r in rows:
        if r["rounds"]:
            start[r["run_id"], r["turn"]] = min(r["began"], start.get((r["run_id"], r["turn"]), r["began"]))
    for r in rows:
        if r["rounds"]:  # a round begins for all of them at once, and each may take its time to begin
            at, r["began"] = r["began"], start[r["run_id"], r["turn"]]
            if r["last_text"] and at <= r["last_text"]:
                r["gaps"] += 1
                if (at - r["began"]).total_seconds() > QUIET:
                    r["long"] = [[r["began"].timestamp(), at.timestamp()], *(r["long"] or ())]
        r["from"] = r["began"].timestamp()
        # nothing is expected of one that had finished: its silence begins when it was woken
        if L := away.get((r["run_id"], r["agent_id"])):
            r["long"] = [(a, b) for a, b in ((until(L, a, b), b) for a, b in r["long"] or ()) if b - a > QUIET]
            woken = until(L, r["from"], r["from"] + 1e-6)
            r["from"] = woken if woken < float("inf") else r["from"]
    rows.sort(key=lambda r: (r["began"], r["seq"]))
    last, newest = {}, defaultdict(int)
    for r in rows:
        key = r["run_id"], r["agent_id"]
        last[key] = max(last.get(key, 0), r["turn"])
        newest[r["run_id"]] = max(newest[r["run_id"]], r["turn"])
    active = Active(c, pid, ids, away) if any(r["long"] for r in rows) else None
    nodes, earlier, out, per, work, quiet = {}, defaultdict(lambda: [0, []]), [], defaultdict(int), [], []
    for r in rows:
        key = r["run_id"], r["agent_id"]
        asset, run = about[key[0]]["kind"] == "asset", about[key[0]]
        a = nodes.setdefault(
            key,
            {
                "node": "|".join(key),
                "turns": 0,
                "judged": 0,
                "bits": defaultdict(int),
                "both": 0,
                "texts": False,
                "tells": False,
                "tools": False,
                "unknown": 0,
                "asset": asset,
                "hides": asset or harness.get(key) in HIDES,
            },
        )
        over = run["status"] != "running" or r["turn"] < (newest[key[0]] if r["rounds"] else last[key])
        a["turns"] += 1
        for x in ("texts", "tells", "tools"):
            a[x] = a[x] or bool(r[x])
        a["unknown"] += r["unknown"]
        bits = (
            NO_OUTPUT * (over and not r["did"] and not a["hides"] and not (r["rounds"] and (*key, r["turn"]) in said))
            + CUT * bool(r["cut"])
            + INFERRED * bool(r["guess"])
            + SAME * bool(r["same"])
            + FORM * bool(r["alike"] and not r["same"])
            + LEFT * (r["dropped"] > 0 and not asset)
        )
        own = earlier[key[1] if asset else key]  # an asset's agents go on in its next run, others don't
        if own[0] >= GAPS:
            a["judged"] += 1
            bits += SILENT * any(
                sum(x < e - s for x in own[1]) + own[0] - len(own[1]) >= SHARE * own[0] and active.half(key, s, e)
                for s, e in r["long"] or ()
            )
        own[0] += r["gaps"]
        for s, e in r["long"] or ():
            own[1].append(e - s)
            quiet.append((s, e))
        if r["last_text"] and r["last_text"].timestamp() > r["from"]:
            work.append((r["from"], r["last_text"].timestamp()))
        for b in (NO_OUTPUT, CUT, INFERRED, SAME, FORM, LEFT, SILENT):
            a["bits"][b] += bool(bits & b)
        a["both"] += bits & (NO_OUTPUT + CUT) == NO_OUTPUT + CUT
        if (k := place(r["run_id"], r["turn"] if r["rounds"] else None, r["began"])) is not None:
            per[k, key] += 1
            if bits:
                out.append((k, key, r["seq"], bits))
    index, agents = {key: i for i, key in enumerate(nodes)}, []
    for a in nodes.values():
        n = a["bits"]
        told = {
            "no_output": not a["hides"],
            "cut_off": a["tells"],
            "same_text": a["texts"],
            "same_form": a["texts"],
            "not_retried": a["tools"] and not a["asset"],
            "silent": a["judged"] > 0,
        }
        agents.append(
            {
                "node": a["node"],
                "turns": a["turns"],
                **{x: n[b] if told[x] else None for x, b in zip(NAMES, (NO_OUTPUT, CUT, SAME, FORM, LEFT, SILENT))},
                "cut_off_inferred": n[INFERRED] if told["cut_off"] else None,
                "no_output_cut_off": a["both"] if told["no_output"] and told["cut_off"] else None,
                "judged_for_silence": a["judged"],
                "failed_unknown": a["unknown"],
                "silence": "nothing reported" if a["hides"] else "silent",
                "not_reported": [x for x in NAMES if not told[x]],
            }
        )
    when = lambda t: datetime.fromtimestamp(t, timezone.utc)
    return {
        "agents": agents,
        "turns": [[k, index[key], seq, bits] for k, key, seq, bits in out],
        "began": sorted([k, index[key], n] for (k, key), n in per.items()),
        "swarm_silent": [[when(s), when(e), n, of] for s, e, n, of in stalls(work, quiet)],
        "since": older and older["ts"],
        "more": len(out) > TURNS or older is not None,
    }


def until(stretches, a, b):
    """The end of the last of these stretches, in order and apart, that overlaps a to b, or a."""
    i = bisect_left(stretches, (b,))
    return max(a, stretches[i - 1][1]) if i else a


def since(found, first):
    """The answer with steps counted from `first`. What began before it is added up for each agent in `before`: turns,
    and how many of them have each flag."""
    b, early = found["behavior"], defaultdict(lambda: [0] * 8)
    if b is None:
        return found
    for k, a, n in b["began"]:
        if k < first:
            early[a][0] += n
    for k, a, _, bits in b["turns"]:
        if k < first:
            for i in range(7):
                early[a][i + 1] += bits >> i & 1
    late = lambda name: [[x[0] - first, *x[1:]] for x in b[name] if x[0] >= first]
    return {
        **found,
        "behavior": {
            **b,
            "turns": late("turns")[-TURNS:],
            "began": late("began"),
            "before": [[a, *x] for a, x in sorted(early.items())],
        },
    }


class Active:
    """Who was active when, by the minute."""

    def __init__(self, c, pid, ids, away):
        # what the program says about an agent is not the agent's doing
        self.away, self.bit, self.at, self.span = away, {}, defaultdict(list), {}
        for r in c.execute(
            """select run_id, agent_id, floor(date_part('epoch', ts) / 60)::bigint as m,
                              min(date_part('epoch', ts)) as lo, max(date_part('epoch', ts)) as hi
                              from events where project_id = %s and run_id = any(%s) and agent_id is not null
                               and not (kind = 'state' and coalesce(payload->>'by', '') = 'program')
                                   group by 1, 2, 3""",
            (pid, ids),
        ):
            key = r["run_id"], r["agent_id"]
            b = self.bit.setdefault(key, 1 << len(self.bit))
            self.at[r["m"]].append((b, r["lo"], r["hi"]))
            lo, hi = self.span.get(key, (r["lo"], r["hi"]))
            self.span[key] = min(lo, r["lo"]), max(hi, r["hi"])
        self.minutes, self.all = sorted(self.at), {m: sum(b for b, _, _ in L) for m, L in self.at.items()}

    def half(self, me, s, e):
        """Whether at least half of the other agents that were there did something between s and e. One that had
        finished counts only if it did."""
        there = sum(self.bit[k] for k, (lo, hi) in self.span.items() if k != me and lo < e and hi > s)
        gone = sum(self.bit[k] for k, L in self.away.items() if k in self.bit and until(L, s, e) > s)
        enough = lambda: (n := (there & ~gone | there & seen).bit_count()) and 2 * (seen & there).bit_count() >= n
        seen, first, end = 0, int(s // 60), int(e // 60)
        for b, lo, hi in (*self.at.get(first, ()), *self.at.get(end, ())):
            if s < lo < e or s < hi < e:
                seen |= b
        for m in self.minutes[bisect_left(self.minutes, first + 1) : bisect_left(self.minutes, end)]:
            seen |= self.all[m]
            if enough():
                return True
        return bool(enough())


def stalls(work, quiet):
    """Stretches of a minute or more in which over half of the agents at work, and at least two, were in a gap of more
    than ten minutes: start, end, the most that were silent at once, and how many were at work then."""
    marks = sorted(
        [(s, 0, 1) for s, _ in work]
        + [(e, 0, -1) for _, e in work]
        + [(s, 1, 1) for s, _ in quiet]
        + [(e, 1, -1) for _, e in quiet]
    )
    n, out, since, most, i = [0, 0], [], None, (0, 0), 0
    while i < len(marks):
        t = marks[i][0]
        while i < len(marks) and marks[i][0] == t:
            n[marks[i][1]] += marks[i][2]
            i += 1
        if n[1] >= 2 and 2 * n[1] > n[0]:
            since, most = since if since is not None else t, max(most, (n[1], n[0]))
        elif since is not None:
            if t - since >= 60:
                out.append((since, t, *most))
            since, most = None, (0, 0)
    return out
