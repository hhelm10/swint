"""An unhandled error leaves a trace that can be acted on and quotes nothing."""

import json

import psycopg
from test_api import H, batch, env  # noqa: F401

from swint_server import reads

SECRET = "the text of a transcript"


def test_errors_are_reported_without_their_text(env, monkeypatch, caplog):  # noqa: F811
    c, k = env
    c.post("/v1/ingest", json=batch("err", 1), headers=H(k["a"]["ingest"]))

    def broken(c, pid, run_id):
        c.execute("select %s::int", (SECRET,))

    monkeypatch.setattr(reads, "found", broken)
    r = c.get(f"/v1/runs/err/usage?agent={SECRET}", headers=H(k["a"]["read"]))
    assert r.status_code == 500 and r.json()["detail"] == "internal error"
    lines = [x for x in caplog.records if "unhandled error" in x.getMessage()]
    assert len(lines) == 1 and lines[0].exc_info is None
    e = json.loads(lines[0].getMessage())
    assert e["id"] == r.json()["id"] and e["service"] == "swint-api" and e["route"] == "/v1/runs/{run_id}/usage"
    assert (
        e["type"] == psycopg.errors.InvalidTextRepresentation.__name__
        and e["code"] == "22P02"
        and any("test_errors.py" in x for x in e["at"])
    )
    assert SECRET not in caplog.text and k["a"]["read"] not in caplog.text
