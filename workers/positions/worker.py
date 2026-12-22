"""Works out where the agents of finished runs are, and adds the positions as events. It reads a run and never changes
it.

    python worker.py            look for finished runs, again and again
    python worker.py --once     do what there is to do, then end

Each run is worked out in a process of its own, with a limit on time and memory. If that fails, the run stays as it was
and is not tried again until the worker is started anew. All events of a run are added together or not at all."""

import argparse
import hashlib
import json
import logging
import os
import resource
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

HERE = os.path.dirname(os.path.abspath(__file__))
BY = "swint.positions"
# PKPS last: a reader that knows only one space takes the latest
SPACES = (("plain", "swint.plain.1"), ("pkps", "swint.pkps.1"))
AXES = ["dimension 1", "dimension 2", "dimension 3"]
SECONDS, MEMORY = 900, 1500 * 2**20  # for one run
LEAST, TEXTS, BYTES = 10, 4000, 20_000_000  # texts: too few say nothing, and more than this are not read
EVERY = 60
# tokenizers would start a thread per processor of the host: too much for MEMORY where there are many
ALONE = {"RAYON_NUM_THREADS": "1", "TOKENIZERS_PARALLELISM": "false"}
NUMBER = "payload->>'round' ~ '^[0-9]{1,6}$'"
START = "No message yet."  # what an agent has been asked before the first message reaches it
log = logging.getLogger("positions")

# The database shows this role only projects that are switched on. Finished runs that work in rounds and have no
# positions, whoever sent them: the sender's own always count.
WAITING = f"""select r.project_id, r.id, r.org_id from runs r
 where r.ended_at is not null and r.mode is distinct from 'dry-run'
     and not (r.project_id::text || ' ' || r.id = any(%s))
   and exists (select 1 from events e where e.project_id = r.project_id and e.run_id = r.id and e.kind = 'output'
       and e.agent_id is not null and {NUMBER.replace("payload", "e.payload")})
   and not exists (select 1 from events e where e.project_id = r.project_id and e.run_id = r.id
       and e.kind = 'observation' and e.payload->>'feature' in ('position', 'position-frame'))
 order by r.ended_at desc limit 20"""


class Skip(Exception):
    """There is nothing to work out, and why."""


def rows_of(c, run):
    """(agents, texts, what each had been asked, agent numbers, rounds) of one run."""
    size = c.execute(
        f"""select count(*) as n, coalesce(sum(length(payload->>'text')), 0) as b from events where project_id = %s
            and run_id = %s and kind in ('output', 'message') and {NUMBER}""",
        run,
    ).fetchone()
    if size["n"] > 5 * TEXTS or size["b"] > BYTES:
        raise Skip(f"too large: {size['n']} texts, {size['b']} characters")
    got = c.execute(
        f"""select kind, agent_id, (payload->>'round')::int as round,
                        case when jsonb_typeof(payload->'text') = 'string' then payload->>'text' end as text,
                               payload->'cut_off' = 'true'::jsonb as cut, refs->>'to' as "to"
                        from events where project_id = %s and run_id = %s and kind in ('output', 'message')
                            and {NUMBER} order by seq""",
        run,
    ).fetchall()
    last, inbox = {}, {}
    for r in got:
        if r["kind"] == "output" and r["agent_id"]:
            # the last output of a round stands for it
            last[r["agent_id"], r["round"]] = None if r["cut"] else (r["text"] or "").strip() or None
        elif r["kind"] == "message" and r["to"] and (r["text"] or "").strip():
            inbox.setdefault(r["to"], {}).setdefault(r["round"], []).append(r["text"])
    keys = sorted(k for k, t in last.items() if t)
    agents = sorted({a for a, _ in keys})
    if len(keys) < LEAST or len(agents) < 2:
        raise Skip(f"too little: {len(keys)} texts of {len(agents)} agents")
    if len(keys) > TEXTS:
        raise Skip(f"too large: {len(keys)} texts")

    def asked(a, k):
        """What was last said to the agent before this round: a message is read in the round after it was sent."""
        before = [r for r in inbox.get(a, {}) if r < k]
        return "\n".join(inbox[a][max(before)]) if before else START

    return (
        agents,
        [last[k] for k in keys],
        [asked(*k) for k in keys],
        [agents.index(a) for a, _ in keys],
        [k for _, k in keys],
    )


def events_of(run, agents, f):
    """The events to add: (id, payload). The ids follow from what they say, so adding them twice changes nothing."""
    out = []
    for what, space in SPACES:
        for (a, k), p in zip(f["at"], f[what]):
            out.append(
                {
                    "feature": "position",
                    "about": agents[a],
                    "round": k,
                    "space": space,
                    "position": [round(float(v), 5) for v in p],
                }
            )
        out.append(
            {
                "feature": "position-frame",
                "space": space,
                "axes": AXES,
                "method": what,
                "agreement": None if f["agreement"] is None else round(f["agreement"], 3),
                "texts": f["texts"],
                "without_match": f["without_match"],
                "shown": round(f["shown"][what], 3),
            }
        )
    name = lambda p: (
        BY
        + ":"
        + hashlib.sha256(
            "\0".join(
                [str(run[0]), run[1], p["space"], p["feature"], str(p.get("about")), str(p.get("round"))]
            ).encode()
        ).hexdigest()[:32]
    )
    return [(name(p), {**p, "by": BY}) for p in out]


def connect():
    return psycopg.connect(
        os.environ["SWINT_POSITIONS_DSN"],
        row_factory=dict_row,
        connect_timeout=10,
        application_name=BY,
        options="-c statement_timeout=60000",
    )


def one(project, run_id):
    """Works out one run. In its own process: see `apart`."""
    from model import Model, masker
    from space import fit

    run = (project, run_id)
    with connect() as c:
        agents, texts, asked, who, rounds = rows_of(c, run)
    hide, model = masker(agents), Model()
    v = model([hide(t) for t in texts] + [hide(t) for t in asked])
    new = events_of(run, agents, fit(v[: len(texts)], v[len(texts) :], who, rounds))
    now = datetime.now(timezone.utc)
    with connect() as c:  # one transaction
        org = c.execute("select org_id from runs where project_id = %s and id = %s", run).fetchone()["org_id"]
        with c.cursor() as cur:
            cur.executemany(
                """insert into events (project_id, id, org_id, run_id, ts, kind, payload)
                    values (%s, %s, %s, %s, %s, 'observation', %s) on conflict do nothing""",
                [(project, i, org, run_id, now, Jsonb(p)) for i, p in new],
            )
    return len(new)


def limit():
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    os.nice(10)


def apart(project, run_id, seconds=None):
    """(whether positions were added, what happened). Never raises for what is wrong with a run."""
    seconds = seconds or SECONDS
    try:
        p = subprocess.run(
            [sys.executable, os.path.abspath(__file__), "--run", str(project), run_id],
            capture_output=True,
            text=True,
            timeout=seconds,
            preexec_fn=limit,
            env={**os.environ, **ALONE},
        )
    except subprocess.TimeoutExpired:
        return False, f"took longer than {seconds} seconds"
    said = (p.stdout.strip().splitlines() or [""])[-1]
    # never what is on stderr: it can hold what an agent wrote
    return p.returncode == 0, said if p.returncode in (0, 3, 4) else f"ended with code {p.returncode}"


def look(done):
    """One look at the database. Returns how many runs were worked on. `done`: runs not to try again."""
    with connect() as c:
        found = c.execute(WAITING, (sorted(f"{p} {r}" for p, r in done),)).fetchall()
    n = 0
    for r in found:
        key = (str(r["project_id"]), r["id"])
        if key in done:
            continue
        done.add(key)
        began = time.monotonic()
        ok, said = apart(*key)
        n += 1
        log.info(
            "%s", json.dumps({"run": r["id"], "ok": ok, "said": said, "seconds": round(time.monotonic() - began, 1)})
        )
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--run", nargs=2, metavar=("PROJECT", "RUN"), help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.run:
        try:
            print(f"added {one(*a.run)} events")
        except Skip as e:
            print(f"left out: {e}")
            sys.exit(3)
        # a panic in tokenizers is no Exception. Only its kind and the place: its message can hold what an agent wrote
        except BaseException as e:
            place = [
                f for f in traceback.extract_tb(e.__traceback__) if os.path.dirname(os.path.abspath(f.filename)) == HERE
            ][-1]
            print(f"failed: {type(e).__name__} at {os.path.basename(place.filename)}:{place.lineno}")
            sys.exit(4)
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    from model import check

    check()
    done = set()
    while True:
        try:
            n = look(done)
        # the database is away: try again later. Its message may name the host, so only its kind is written down
        except psycopg.Error as e:
            log.warning("database: %s", type(e).__name__)
            n = 0
            if a.once:
                sys.exit(1)
        if a.once and not n:
            return
        if not n:
            time.sleep(EVERY)


if __name__ == "__main__":
    main()
