"""The examples in client/tests/vectors, which the client's tests make or read too. Only the last test needs a
database."""

import json
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature

from test_api import H, env, key  # noqa: F401

from swint_server.ingest import Batch, dropped
from swint_server.connections import PREFIX, Envelope, Message, check, key_id, parse_key, raw

HERE = Path(__file__).resolve().parents[2] / "client" / "tests" / "vectors"


def test_the_batch_is_taken_whole():
    b = Batch.model_validate(json.loads((HERE / "batch.json").read_text())["batch"])
    assert (
        dropped(b) == []
        and len(b.events) == 7
        and len(b.edges) == 1
        and b.edges[0].evidence in {e.id for e in b.events}
    )


def test_the_agent_message_is_read_as_its_watch_signed_it():
    d = json.loads((HERE / "agent_message.json").read_text())
    e = Envelope.model_validate(d["envelope"])
    payload, sigs = raw(e)
    m = Message.model_validate(json.loads(payload))
    assert (m.id, m.from_run, m.to, m.text, m.issued, m.expires) == tuple(
        d["message"][k] for k in ("id", "from", "to", "text", "issued", "expires")
    )
    public = parse_key(d["watch_key"])
    assert e.key == key_id(public) and PREFIX + payload == d["signed"].encode()
    check(public, PREFIX + payload, *sigs)
    with pytest.raises(InvalidSignature):
        check(public, PREFIX + payload.replace(b"release", b"Release"), *sigs)


def test_the_batch_is_stored_as_sent(env):
    c, k = env
    body = json.loads((HERE / "batch.json").read_text())["batch"]
    r = c.post("/v1/ingest", json=body, headers=H(k["a"]["ingest"]))
    assert r.status_code == 200 and r.json()["inserted"] == 7 and "ignored" not in r.json(), r.text
    got = c.get(f"/v1/runs/{body['run']['id']}/events", headers=H(k["a"]["read"])).json()["events"]
    assert {e["id"]: (e["kind"], e["payload"]) for e in got} == {
        e["id"]: (e["kind"], e["payload"]) for e in body["events"]
    }
