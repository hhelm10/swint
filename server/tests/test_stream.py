"""Live events, over a real connection: the test client cannot read a response that has not ended."""

import json
import os
import queue
import socket
import threading
import time

import httpx
import psycopg
import pytest
import uvicorn
from test_api import H, batch, env, ulid  # noqa: F401

from swint_server import db, stream
from swint_server.app import app


@pytest.fixture(scope="module")
def live(env):  # noqa: F811
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    srv = uvicorn.Server(uvicorn.Config(app, log_config=None, log_level=None, timeout_graceful_shutdown=1))
    th = threading.Thread(target=srv.run, kwargs={"sockets": [s]}, daemon=True)
    th.start()
    settle(lambda: srv.started, 20)  # before that, connections are refused
    with httpx.Client(base_url=f"http://127.0.0.1:{s.getsockname()[1]}", timeout=10) as c:
        yield c, env[1]
    srv.should_exit = True
    th.join(5)


class Reader:
    """Reads a stream in the background; `get` waits for the next message."""

    def __init__(self, c, path, key, **headers):
        self.q, self.stop = queue.Queue(), threading.Event()
        self.th = threading.Thread(target=self._run, args=(c, path, {**H(key), **headers}), daemon=True)
        self.th.start()
        assert self.get(("beat", "status"))[0] == "beat"

    def _run(self, c, path, headers):
        with c.stream("GET", path, headers=headers) as r:
            if r.status_code != 200:
                return self.q.put(("status", r.status_code))
            name = None
            for line in r.iter_lines():
                if self.stop.is_set():
                    return
                if line.startswith("event: "):
                    name = line[7:]
                elif line.startswith("data:"):
                    self.q.put((name, json.loads(line[6:]) if line[6:] else None))
        self.q.put(("end", None))

    def get(self, names=("events",), timeout=5):
        end = time.monotonic() + timeout
        while True:
            m = self.q.get(timeout=max(0.01, end - time.monotonic()))
            if m[0] in names:
                return m


def post(c, key, run, n=1, **event):
    b = batch(run, n)
    for i, e in enumerate(b["events"]):
        e.update(id=ulid(i), **event)
    assert c.post("/v1/ingest", json=b, headers=H(key)).status_code == 200


def settle(check, timeout=5):
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end
        time.sleep(0.02)


def test_events_arrive_at_once_and_in_order(live):
    c, k = live
    post(c, k["a"]["ingest"], "s1", 3)
    r = Reader(c, "/v1/runs/s1/stream", k["a"]["read"])
    first = r.get()[1]
    assert len(first["events"]) == 3 and first["next"] == first["events"][-1]["seq"]
    t = time.monotonic()
    post(c, k["a"]["ingest"], "s1", 1, payload={"text": "line\nbreak"})
    got = r.get()[1]["events"]
    assert time.monotonic() - t < 2 and [e["payload"] for e in got] == [{"text": "line\nbreak"}]
    post(c, k["a"]["ingest"], "s2")  # another run wakes nobody here
    post(c, k["b"]["ingest"], "s1")  # nor does another organization's run of the same name
    post(c, k["a"]["ingest"], "s1", 450)  # more than a page
    seqs = []
    while len(seqs) < 450:
        seqs += [e["seq"] for e in r.get()[1]["events"]]
    assert len(seqs) == 450 and seqs == sorted(set(seqs)) and seqs[0] > got[0]["seq"]
    again = Reader(c, "/v1/runs/s1/stream?after=0", k["a"]["read"], **{"Last-Event-ID": str(seqs[-2])})
    assert [e["seq"] for e in again.get()[1]["events"]] == seqs[-1:]
    only = Reader(c, f"/v1/runs/s1/stream?after={seqs[-1]}&kind=output&agent=x", k["a"]["read"])
    post(c, k["a"]["ingest"], "s1")
    post(c, k["a"]["ingest"], "s1", 1, kind="output", agent_id="x")
    assert [e["kind"] for e in only.get()[1]["events"]] == ["output"]


def test_several_kinds_and_short_texts(live):
    c, k = live
    post(c, k["a"]["ingest"], "talk")
    short = Reader(c, "/v1/runs/talk/stream?kind=output,message&text=3", k["a"]["read"])
    for kind in ("output", "tool_result", "message"):
        post(c, k["a"]["ingest"], "talk", 1, kind=kind, payload={"text": "abcdef", "n": 1})
    got = short.get()[1]["events"]
    while len(got) < 2:
        got += short.get()[1]["events"]
    read = lambda q: c.get(f"/v1/runs/talk/events?{q}", headers=H(k["a"]["read"])).json()["events"]
    want = [(kind, {"text": "abc", "n": 1}, ["text"]) for kind in ("output", "message")]
    assert (
        [(e["kind"], e["payload"], e["cut"]) for e in got]
        == [(e["kind"], e["payload"], e["cut"]) for e in read("kind=output,message&text=3")]
        == want
    )
    assert [e["kind"] for e in read("kind=output,message&latest=true&limit=1")] == ["message"] and read(
        "kind=output,"
    ) == read("kind=output") != []
    assert "cut" not in read("kind=output")[0]


def test_who_may_listen_and_for_how_long(live, monkeypatch):
    c, k = live
    post(c, k["a"]["ingest"], "s3")
    for key, status in ((k["b"]["read"], 404), (k["a"]["p2_read"], 404), (k["a"]["ingest"], 403), ("swint_x_y", 401)):
        assert c.get("/v1/runs/s3/stream", headers=H(key)).status_code == status
    monkeypatch.setattr(stream, "PER_KEY", 0)
    busy = c.get("/v1/runs/s3/stream", headers=H(k["a"]["read"]))
    assert busy.status_code == 429 and busy.headers["retry-after"] == "5"
    monkeypatch.undo()
    monkeypatch.setattr(stream, "BEAT", 0.1)
    from test_api import key

    with db.owner_conn() as oc:
        org = oc.execute(
            "select o.name from orgs o join api_keys a on a.org_id = o.id where a.prefix = %s",
            (k["a"]["read"].split("_")[1],),
        ).fetchone()["name"]
    mine = key(org, "short", "--scopes", "read", "--project", "p1")
    r = Reader(c, "/v1/runs/s3/stream", mine)
    r.get(("beat",))
    with db.owner_conn() as oc:
        oc.execute("update api_keys set revoked_at = now() where prefix = %s", (mine.split("_")[1],))
        oc.commit()
    r.get(("end",))  # a revoked key stops hearing
    monkeypatch.setattr(stream, "LIFE", 0.3)
    Reader(c, "/v1/runs/s3/stream", k["a"]["read"]).get(("end",))


def test_a_reader_that_leaves_is_forgotten(live, monkeypatch):
    c, k = live
    monkeypatch.setattr(stream, "BEAT", 0.1)
    post(c, k["a"]["ingest"], "s4")
    r = Reader(c, "/v1/runs/s4/stream", k["a"]["read"])
    run = next(x for x in stream.hub.waiting if x.endswith(":s4"))
    r.stop.set()
    settle(lambda: run not in stream.hub.waiting)


@pytest.mark.skipif(
    not os.environ.get("SWINT_TEST_SUPERUSER_DSN"), reason="only a superuser can end another role's connection"
)
def test_it_survives_losing_the_database(live):
    c, k = live
    post(c, k["a"]["ingest"], "s5")
    r = Reader(c, "/v1/runs/s5/stream", k["a"]["read"])
    r.get()
    with psycopg.connect(os.environ["SWINT_TEST_SUPERUSER_DSN"]) as su:
        n = su.execute(
            "select count(pg_terminate_backend(pid)) from pg_stat_activity where query like 'listen swint_events%'"
        ).fetchone()[0]
    assert n >= 1
    post(c, k["a"]["ingest"], "s5")
    assert r.get(timeout=8)[1]["events"]
