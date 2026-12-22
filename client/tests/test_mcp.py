"""`swint mcp` as Claude Code starts it: the real command in its own process, with messages that were really signed and
checked."""

import json
import os
import select
import subprocess
import sys
import time

import pytest

from swint import commands, control

pytest.importorskip("cryptography")
from test_control import SID, Api, here, listener  # noqa: E402, F401

NEW = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}


class Client:
    def __init__(self, *args, **env):
        self.n = 0
        self.p = subprocess.Popen(
            [sys.executable, "-m", "swint.cli", "mcp", *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env={**os.environ, "SWINT_STATE": str(control.FOLDER.parent), "CLAUDE_CODE_SESSION_ID": SID, **env},
        )

    def put(self, **m):
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", **m}) + "\n")

    def hear(self, wait=10):
        assert select.select([self.p.stdout], [], [], wait)[0], "nothing came"
        return json.loads(self.p.stdout.readline())

    def ask(self, method, _id=None, **params):
        self.n += 1
        self.put(id=_id or self.n, method=method, params=params)
        return self.hear()

    def read(self):
        return self.ask("tools/call", name="read_messages")["result"]["content"][0]["text"]


@pytest.fixture
def client(here):  # noqa: F811
    c = Client()
    yield c
    c.p.kill()
    c.p.wait()


def test_reading_is_the_receipt(client):
    api = Api()
    w = listener(api)
    assert client.ask("initialize", protocolVersion="2025-06-18")["result"]["protocolVersion"] == "2025-06-18"
    client.put(method="notifications/initialized")
    t, _ = client.ask("tools/list")["result"]["tools"]
    assert t["name"] == "read_messages" and t["_meta"] == {
        "anthropic/alwaysLoad": True,
        "anthropic/maxResultSizeChars": 200_000,
    }
    assert client.read() == "No new messages."
    api.command("message", args={"text": "use the other branch\u2713"})
    api.command("message", args={"text": "and then rest"})
    api.command("stop")
    w.tick()
    w.tick()
    # it waits: nobody has read it
    assert api.receipts()[:2] == [("01", "taken"), ("02", "taken")] and ("01", "delivered") not in api.receipts()
    text = client.read()
    assert text.startswith("use the other branch\u2713") and text.index("\u2713") < text.index("and then rest")
    assert client.read() == "No new messages."
    w.tick()
    assert {("01", "delivered"), ("02", "delivered")} <= set(api.receipts())
    assert json.loads((control.FOLDER / SID / "state.json").read_text())["op"] == "stop"  # a message lifts nothing


def test_only_what_the_watcher_accepted(client):
    api = Api()
    w = listener(api, allow=("stop", "pause", "resume"))  # messages were not allowed at the machine
    api.command("message", args={"text": "hello"})
    w.tick()
    assert client.read() == "No new messages." and api.receipts() == [("01", "rejected")]


def test_one_that_expired_is_not_given(client):
    api = Api()
    now = int(time.time() * 1000)
    api.command("message", args={"text": "too late"}, issued=now - 1000, expires=now + 700)
    listener(api).tick()
    time.sleep(0.8)
    assert client.read() == "No new messages."


def test_events(client):
    api = Api()
    w = listener(api)
    api.command("message", args={"text": "before"})
    w.tick()
    d = client.ask("server/discover", _meta=NEW)["result"]
    assert (
        d["supportedVersions"] == ["2026-07-28"]
        and d["resultType"] == "complete"
        and "io.modelcontextprotocol/events" in d["capabilities"]["extensions"]
    )
    (e,) = client.ask("events/list", _meta=NEW)["result"]["events"]
    sub = {"io.modelcontextprotocol/subscriptionId": "s"}
    on = client.ask("events/stream", _id="s", name=e["name"], arguments={}, _meta=NEW)
    assert (
        on["method"] == "notifications/events/active"
        and on["params"]["cursor"] is None
        and on["params"]["_meta"] == sub
    )
    api.command("message", args={"text": "SECRET WORDS"})
    w.tick()
    got = client.hear()
    # not the one from before
    assert (
        got["method"] == "notifications/events/event"
        and got["params"]["eventId"].endswith("02")
        and got["params"]["_meta"] == sub
    )
    assert (
        "SECRET" not in json.dumps(got)
        and got["params"]["data"] == {"id": got["params"]["eventId"]}
        and got["params"]["timestamp"].endswith("Z")
    )
    assert "before" in (text := client.read()) and "SECRET WORDS" in text
    client.put(method="notifications/cancelled", params={"requestId": "s"})
    client.ask("ping")
    api.command("message", args={"text": "after"})
    w.tick()
    assert not select.select([client.p.stdout], [], [], 1.5)[0]


def test_what_it_refuses(client):
    code = lambda method, **p: client.ask(method, **p)["error"]["code"]
    assert (
        code("tools/call", name="run") == -32602
        and code("tools/call", name="read_messages", arguments={"session": "another"}) == -32602
    )
    assert code("tools/list", _meta={"io.modelcontextprotocol/protocolVersion": "2031-01-01"}) == -32022
    assert code("events/list") == code("resources/list") == -32601  # events belong to the newer version only
    assert (
        code("events/poll", name="message.received", _meta=NEW) == -32026
        and code("events/stream", name="x", _meta=NEW) == -32023
    )
    for line, want in (
        ("not json", -32700),
        ("[]", -32600),
        ('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":[1]}', -32600),
        ('{"jsonrpc":"2.0","id":{},"method":"ping"}', -32600),
        ('{"id":1,"method":"ping","params":{"_meta":5}}', -32600),
    ):
        client.p.stdin.write(line + "\n")
        assert client.hear()["error"]["code"] == want, line
    assert client.ask("ping")["result"] == {}  # still there
    client.p.stdin.close()
    assert client.p.wait(10) == 0


@pytest.mark.parametrize("session", ["", "../other", "a/b", "x" * 65])
def test_the_session_must_be_named(here, session):  # noqa: F811
    c = Client(CLAUDE_CODE_SESSION_ID=session)
    out, err = c.p.communicate(timeout=20)
    assert c.p.returncode == 1 and "Which session" in err and out == ""


def test_the_operators_message_is_as_written():
    assert commands.spoken({"by": "a@b.c", "args": {"text": "hi"}}) == "hi"
