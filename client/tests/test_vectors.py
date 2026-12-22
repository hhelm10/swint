"""The examples in tests/vectors, which the server's tests read too: a batch, and a message from one agent to
another."""

import base64
import json
import time
from pathlib import Path

import pytest

from swint.claude_code import Session
from swint.commands import Rejected
from swint.links import Links
from swint.redact import redact

HERE = Path(__file__).parent / "vectors"


def test_the_batch_is_what_the_client_makes():
    d = json.loads((HERE / "batch.json").read_text())
    s = Session(capture=d["capture"], host=d["host"])
    events = [e for line in d["transcript"] for e in s.line(line)]
    body = s.body(events)
    assert {**body, "run": redact(body["run"]), "agents": redact(body["agents"]), "edges": s.edges} == d["batch"]
    # the token and the thinking stay here
    assert "ghp_" not in json.dumps(d["batch"]) and "never sent" not in json.dumps(d["batch"])


def test_the_agent_message_is_read_as_its_watch_signed_it():
    d = json.loads((HERE / "agent_message.json").read_text())
    m = d["message"]
    assert base64.b64decode(d["envelope"]["payload"]).decode() == d["signed"].split("\n", 1)[1]
    here = Links(m["to"], m["project"])
    here.join(
        {
            "id": "c1",
            "by": "op",
            "expires": int(time.time() * 1000) + 3600_000,
            "args": {
                "connection": m["connection"],
                "ways": "both",
                "a": {"run": m["from"], "name": "builder", "key": d["watch_key"]},
                "b": {"run": m["to"], "name": "me", "key": here.key.text},
            },
        }
    )
    got = here.read(d["envelope"], now=m["issued"] + 1000)
    assert (
        got["id"] == m["id"]
        and got["args"] == {"text": m["text"]}
        and got["run"] == m["from"]
        and got["name"] == "builder"
    )
    changed = {
        **d["envelope"],
        "payload": base64.b64encode(d["signed"].split("\n", 1)[1].replace("release", "Release").encode()).decode(),
    }
    with pytest.raises(Rejected, match="not signed"):
        here.read(changed, now=m["issued"] + 1000)
