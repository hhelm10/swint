"""The model gateway against a stand-in for a provider, over real sockets. Nothing here calls a real one."""

import http.client
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from swint import gateway, swarm

KEY = "sk-or-the-real-key"
PRICES = {
    "openrouter:lab/small": {"input": 1.0, "output": 2.0},
    "openai:gpt": {"input": 1.0, "output": 2.0},
    "openai:embed": {"input": 1.0, "output": 0},
}


class Upstream:
    """`say(handler, body)` may answer itself; otherwise an ordinary answer, as a stream if asked."""

    how = {}  # how its answers end, if it tells

    def __init__(self, cost=0.001, say=None):
        self.seen, self.cost, self.say, self.now, self.most, self.lock, up = [], cost, say, 0, 0, threading.Lock(), self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, status, body, kind="application/json", **headers):
                self.send_response(status)
                for k, v in {"Content-Type": kind, **headers}.items():
                    self.send_header(k.replace("_", "-"), v)
                self.end_headers()
                self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with up.lock:
                    up.seen.append((self.path, dict(self.headers), body))
                    up.now += 1
                    up.most = max(up.most, up.now)
                try:
                    if not (up.say and up.say(self, body)):
                        self.reply(
                            200,
                            up.sse()
                            if body.get("stream")
                            else {
                                "choices": [{"message": {"role": "assistant", "content": "hi"}, **up.how}],
                                "usage": up.usage(),
                            },
                            "text/event-stream" if body.get("stream") else "application/json",
                        )
                except OSError:
                    pass
                finally:
                    with up.lock:
                        up.now -= 1

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads, self.server.block_on_close = True, False
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def usage(self):
        return {
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "prompt_tokens_details": {"cached_tokens": 40},
            **({} if self.cost is None else {"cost": self.cost}),
        }

    def sse(self, usage=True, done=True):
        data = lambda o: b"data: " + json.dumps(o).encode() + b"\n\n"
        return (
            b": OPENROUTER PROCESSING\n\n"
            + data({"choices": [{"delta": {"content": "h"}}]})
            + data({"choices": [{"delta": {"content": "i"}}]})
            + (data({"choices": [], "usage": self.usage()}) if usage else b"")
            + (b"data: [DONE]\n\n" if done else b"")
        )

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def gate(monkeypatch):
    made = []

    def gate(usd=1.0, more=None, **kw):
        up = Upstream(**kw)
        for p in gateway.PROVIDERS:
            monkeypatch.setitem(gateway.PROVIDERS, p, up.url)
        calls, full = [], []
        g = gateway.Gateway(
            usd,
            {
                "openrouter": ("openrouter", KEY),
                "openai": ("openai", KEY),
                "anthropic": ("anthropic", KEY),
                "google": ("google", KEY),
            },
            {
                **PRICES,
                "anthropic:claude-x": {"input": 10, "output": 50},
                "google:gemini-4-x": {"input": 10, "output": 50},
                "google:gemini-3-x": {"input": 10, "output": 50},
                **(more or {}),
            },
            calls.append,
            lambda: full.append(1),
        ).start()
        made.extend([g, up])
        return g, up, calls, full

    yield gate
    for x in made:
        x.close()


def ask(g, path="/openrouter/v1/chat/completions", token=None, headers=None, method="POST", raw=None, **body):
    c = http.client.HTTPConnection("127.0.0.1", g.server.server_port, timeout=20)
    kind = (
        {"input": "x"}
        if path.endswith("embeddings")
        else {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 10}
    )
    c.request(
        method,
        path,
        raw if raw is not None else json.dumps({"model": "lab/small", **kind, **body}),
        {"Authorization": f"Bearer {token or g.token}", **(headers or {})},
    )
    r = c.getresponse()
    text = r.read()
    return r.status, (json.loads(text) if r.headers["Content-Type"] == "application/json" else text), r.headers


def until(ok):
    end = time.monotonic() + 10
    while not ok():
        assert time.monotonic() < end
        time.sleep(0.01)


def test_a_call_and_what_it_cost(gate):
    g, up, calls, _ = gate()
    status, d, _ = ask(
        g,
        headers={"X-Swint-Agent": "researcher-2"},
        provider={"only": ["host"], "max_price": {"prompt": 99}},
        usage={"include": True},
    )
    path, headers, body = up.seen[0]
    assert (
        status == 200
        and d["choices"][0]["message"]["content"] == "hi"
        and path == "/chat/completions"
        and headers["Authorization"] == f"Bearer {KEY}"
        and "X-Swint-Agent" not in headers
    )
    assert body == {
        "model": "lab/small",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 10,
        "provider": {"only": ["host"], "max_price": {"prompt": 1.0, "completion": 2.0, "request": 0}},
    }
    (call,) = calls
    assert {k: v for k, v in call.items() if k not in ("id", "ts")} == {
        "agent": "researcher-2",
        "provider": "openrouter",
        "model": "lab/small",
        "input_tokens": 60,
        "output_tokens": 10,
        "cache_read_tokens": 40,
        "cache_write_tokens": 0,
        "cost_usd": 0.001,
        "cost_source": "provider",
    }
    ask(g, "/openai/v1/chat/completions", model="gpt")
    assert (calls[1]["cost_usd"], calls[1]["cost_source"]) == (0.001, "provider") and "provider" not in up.seen[1][2]
    up.cost = None  # as OpenAI answers: tokens, and no price
    ask(g, "/openai/v1/chat/completions", model="gpt")
    assert (calls[2]["cost_usd"], calls[2]["cost_source"], calls[2]["agent"]) == (0.00012, "estimate", None)
    assert (
        ask(g, "/openai/v1/embeddings", model="embed")[0] == 200
        and up.seen[3][0] == "/embeddings"
        and calls[3]["cost_usd"] == 0.0001
    )
    up.say = lambda h, b: (
        h.reply(
            200,
            {
                "choices": [],
                "usage": {"cost": 0.001, "is_byok": True, "cost_details": {"upstream_inference_cost": 0.02}},
            },
        )
        or True
    )
    ask(g)
    assert g.dearer == "lab/small"
    assert calls[4]["cost_usd"] == 0.021  # the account's own key with the maker: paid there as well
    up.say = lambda h, b: h.reply(200, {"choices": []}) or True
    n = ask(g)[0]
    assert (
        n == 200
        and calls[5]["cost_source"] == "estimate"
        and calls[5]["cost_usd"] > 2e-5
        and g.purse.held == {}
        and g.calls == {}
    )
    ask(g, raw=json.dumps({"model": "lab/small", "messages": [{"role": "user", "content": "x"}]}))
    assert up.seen[-1][2]["max_tokens"] == swarm.ROOM


def test_streams(gate):
    g, up, calls, _ = gate()
    status, text, h = ask(g, stream=True)
    assert (
        status == 200
        and h["Content-Type"] == "text/event-stream"
        and b"OPENROUTER" in text
        and b"usage" not in text
        and text.rstrip().endswith(b"[DONE]")
        and calls[0]["cost_usd"] == 0.001
    )
    assert b"usage" in ask(g, stream=True, stream_options={"include_usage": True})[1]
    ask(g, "/openai/v1/chat/completions", model="gpt", stream=True)
    assert up.seen[-1][2]["stream_options"] == {"include_usage": True} and len(calls) == 3
    up.say = lambda h, b: h.reply(200, up.sse(usage=False), "text/event-stream") or True
    ask(g, stream=True)
    # nothing said about the cost: the most it can be
    assert calls[3]["cost_source"] == "estimate" and calls[3]["cost_usd"] > 2e-5
    go = threading.Event()

    def slow(h, b):
        h.reply(200, up.sse(usage=False, done=False), "text/event-stream")
        h.wfile.flush()
        go.wait(10)
        for _ in range(50):
            h.wfile.write(b"data: " + b" " * 20000 + b'{"choices": []}\n\n')
        h.wfile.write(b"data: " + json.dumps({"choices": [], "usage": up.usage()}).encode() + b"\n\ndata: [DONE]\n\n")
        return True

    up.say = slow
    s = socket.create_connection(("127.0.0.1", g.server.server_port))
    body = json.dumps(
        {"model": "lab/small", "messages": [{"role": "user", "content": "x"}], "max_tokens": 10, "stream": True}
    ).encode()
    s.sendall(
        b"POST /openrouter/v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer "
        + g.token.encode()
        + b"\r\nContent-Length: %d\r\n\r\n" % len(body)
        + body
    )
    got = b""
    while b'"h"' not in got:  # it comes as it is written, not at the end
        got += s.recv(4096)
    assert not go.is_set()
    s.close()  # the program hangs up: what it cost is known all the same
    go.set()
    until(lambda: len(calls) == 5)
    assert (calls[4]["cost_usd"], calls[4]["cost_source"]) == (0.001, "provider") and g.purse.held == {}


def test_the_cap(gate):
    """Every call costs the most it can. Many at once wait for each other, and the sum stays under the cap."""
    g, up, calls, full = gate(usd=0.01)
    body = json.dumps({"model": "lab/small", "messages": [{"role": "user", "content": "x"}], "max_tokens": 500})
    up.cost = (len(body) + 1000) / 1e6
    up.say = lambda h, b: time.sleep(0.02)
    got, lock = [], threading.Lock()

    def one():
        r = ask(g, raw=body)
        with lock:
            got.append((r[0], r[1].get("error", {}).get("code")))

    T = [threading.Thread(target=one) for _ in range(30)]
    [t.start() for t in T]
    [t.join() for t in T]
    assert (
        got.count((200, None)) == 9 == len(calls)
        and got.count((402, "swint_cap")) == 21
        and sum(c["cost_usd"] for c in calls) <= 0.01
        and full
        and up.most > 1
    )
    g, up, calls, full = gate(usd=0.01)
    status, d, _ = ask(g, max_tokens=10_000)
    assert status == 402 and "more than the whole cap" in d["error"]["message"] and not full and up.seen == []
    assert ask(g, n=600)[0] == 402 and ask(g)[0] == 200  # several answers cost as much as several calls
    g.stop()
    assert ask(g)[1]["error"]["code"] == "swint_stopped" and len(up.seen) == 1


def test_what_it_refuses(gate):
    g, up, calls, _ = gate()
    for kw, status in (
        ({"token": "x"}, 401),
        ({"token": KEY}, 401),
        ({"headers": {"Authorization": "Basic x"}}, 401),
        ({"path": "/openrouter/v1/responses"}, 404),
        ({"path": "/other/v1/embeddings"}, 404),
        ({"path": "/openrouter/v1/../x"}, 404),
        ({"method": "GET"}, 404),
        ({"model": "lab/big"}, 403),
        ({"model": 5}, 400),
        ({"raw": "["}, 400),
        ({"raw": "[" * 100_000}, 400),
        ({"raw": '{"model": "lab/small", "top_p": NaN}'}, 400),
        ({"raw": "[]"}, 400),
        ({"plugins": [{"id": "web"}]}, 400),
        ({"models": ["a"]}, 400),
        ({"web_search_options": {}}, 400),
        ({"service_tier": "priority"}, 400),
        ({"provider": {"odd": 1}}, 400),
        ({"tools": [{"type": "openrouter:web_search"}]}, 400),
        ({"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]}, 400),
        ({"messages": [{"role": "user", "content": "x", "audio": {}}]}, 400),
        ({"messages": []}, 400),
        ({"max_tokens": 0}, 400),
        ({"max_tokens": True}, 400),
        ({"max_tokens": 1, "max_completion_tokens": "9"}, 400),
        ({"n": 0}, 400),
        ({"stream": 1}, 400),
        ({"headers": {"X-Swint-Agent": "a b"}}, 400),
        ({"path": "/openai/v1/chat/completions", "model": "gpt", "provider": {}}, 400),
        ({"path": "/openai/v1/chat/completions", "model": "embed"}, 403),
        ({"headers": {"Transfer-Encoding": "chunked", "Content-Length": "x"}}, 411),
    ):
        assert ask(g, **kw)[0] == status, kw
    assert (
        "plugins" in ask(g, plugins=[])[1]["error"]["message"] and up.seen == [] and calls == [] and g.purse.held == {}
    )
    assert (
        ask(
            g,
            messages=[{"role": "user", "content": [{"type": "text", "text": "é" * 10}]}],
            tools=[{"type": "function", "function": {"name": "f"}}],
        )[0]
        == 200
    )


def test_a_provider_that_fails(gate):
    g, up, calls, _ = gate()
    up.say = lambda h, b: h.reply(429, {"error": {"message": f"slow down {KEY}"}}, Retry_After="7") or True
    status, d, h = ask(g)
    assert status == 429 and h["Retry-After"] == "7" and "slow down [key]" in d["error"]["message"]
    up.say = lambda h, b: h.reply(401, {"error": {"message": f"bad key {KEY[:8]}"}}) or True
    status, d, _ = ask(g)
    assert status == 502 and "sk-or" not in json.dumps(d) and calls == []  # refused: no charge
    up.say = lambda h, b: h.reply(302, b"", Location="http://127.0.0.1:1/") or True
    assert ask(g)[0] == 502 and calls == []
    up.say = lambda h, b: h.reply(200, b"<html>") or True
    status, d, h = ask(g)
    # it may have been charged
    assert (
        status == 502 and float(h["X-Swint-Cost"]) == calls[0]["cost_usd"] > 0 and calls[0]["cost_source"] == "estimate"
    )
    up.say = lambda h, b: h.connection.close() or True
    assert ask(g)[0] == 502
    up.close()
    n = len(calls)
    status, d, _ = ask(g)
    assert status == 502 and d["error"]["code"] == "unreachable" and len(calls) == n and g.purse.held == {}


def test_calls_under_way_at_the_end(gate):
    g, up, calls, _ = gate()
    never = threading.Event()
    up.say = lambda h, b: never.wait(10)
    t = threading.Thread(target=lambda: ask(g), daemon=True)
    t.start()
    until(lambda: up.seen)
    g.close()
    assert [c["cost_source"] for c in calls] == ["estimate"] and calls[0]["cost_usd"] > 2e-5
    never.set()
    t.join(5)
    assert len(calls) == 1  # its answer came too late to count again


def test_what_an_ordinary_research_program_sends(gate):
    """A judge with a pinned host and JSON answers, and embeddings as the OpenAI client asks for them. Answers come back
    as they were."""
    g, up, calls, _ = gate()
    up.say = lambda h, b: (
        h.reply(
            200,
            {
                "provider": "Host",
                "model": "lab/small-0324",
                "choices": [{"message": {"content": "{}"}}],
                "usage": up.usage(),
            },
        )
        or True
    )
    sent = {
        "temperature": 0,
        "seed": 7,
        "max_tokens": 50,
        "response_format": {"type": "json_object"},
        "provider": {"only": ["host/us"], "allow_fallbacks": False},
        "reasoning": {"enabled": False},
    }
    status, d, _ = ask(g, **sent, usage={"include": True})
    got = up.seen[0][2]
    assert status == 200 and (d["provider"], d["model"], d["usage"]) == ("Host", "lab/small-0324", up.usage())
    assert (
        {k: got[k] for k in sent if k != "provider"} == {k: v for k, v in sent.items() if k != "provider"}
        and got["provider"]["only"] == ["host/us"]
        and got["provider"]["allow_fallbacks"] is False
    )
    status, d, _ = ask(g, "/openai/v1/embeddings", model="embed", input=["a", "b"], encoding_format="base64")
    assert (
        status == 200
        and up.seen[1][2] == {"model": "embed", "input": ["a", "b"], "encoding_format": "base64"}
        and len(calls) == 2
    )


USED = {
    "input_tokens": 100,
    "output_tokens": 20,
    "cache_read_input_tokens": 1000,
    "cache_creation_input_tokens": 300,
    "cache_creation": {"ephemeral_5m_input_tokens": 200, "ephemeral_1h_input_tokens": 100},
    "inference_geo": "global",
}
COST = (100 * 10 + 1000 * 1 + 200 * 12.5 + 100 * 20 + 20 * 50) / 1e6


def claude(g, headers=None, raw=None, **body):
    d = {"model": "claude-x", "max_tokens": 50, "messages": [{"role": "user", "content": "hello"}], **body}
    c = http.client.HTTPConnection("127.0.0.1", g.server.server_port, timeout=20)
    c.request(
        "POST",
        "/anthropic/v1/messages",
        raw or json.dumps({k: v for k, v in d.items() if v is not ...}),
        {"x-api-key": g.token, **(headers or {})},
    )
    r = c.getresponse()
    text = r.read()
    return r.status, (json.loads(text) if r.headers["Content-Type"] == "application/json" else text)


def messages(usage=USED, end=True, stop=True):
    def say(h, body):
        if not body.get("stream"):
            h.reply(200, {"type": "message", "content": [{"type": "text", "text": "hi"}], "usage": usage})
            return True
        event = lambda d: f"event: {d['type']}\ndata: {json.dumps(d)}\n\n".encode()
        h.reply(
            200,
            event({"type": "message_start", "message": {"usage": {**usage, "output_tokens": 1}}})
            + event({"type": "ping"})
            + event({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}})
            + (
                event(
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "end_turn"},
                        "usage": {"output_tokens": usage["output_tokens"], "input_tokens": None},
                    }
                )
                if end
                else b""
            )
            + (event({"type": "message_stop"}) if stop else b""),
            "text/event-stream",
        )
        return True

    return say


def test_anthropic_messages_and_what_they_cost(gate):
    g, up, calls, _ = gate(say=messages())
    tool = {"name": "look", "description": "d", "input_schema": {"type": "object"}}
    talk = [
        {"role": "user", "content": [{"type": "text", "text": "a", "cache_control": {"type": "ephemeral"}}]},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "s"},
                {"type": "tool_use", "id": "t", "name": "look", "input": {}},
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t", "content": [{"type": "text", "text": "b"}]}],
        },
    ]
    status, d = claude(
        g,
        {"X-Swint-Agent": "r-1", "anthropic-version": "2023-06-01"},
        messages=talk,
        tools=[tool],
        system="be brief",
        thinking={"type": "adaptive"},
        output_config={"effort": "low"},
    )
    path, sent, body = up.seen[0]
    sent = {k.lower(): v for k, v in sent.items()}
    assert (
        status == 200
        and d["content"][0]["text"] == "hi"
        and path == "/messages"
        and sent["x-api-key"] == KEY
        and "authorization" not in sent
        and sent["anthropic-version"] == "2023-06-01"
    )
    assert (
        body["service_tier"] == "standard_only" and body["messages"] == talk and g.token not in json.dumps([sent, body])
    )
    c = calls[0]
    assert abs(c["cost_usd"] - COST) < 1e-9 and (c["agent"], c["provider"], c["model"], c["cost_source"]) == (
        "r-1",
        "anthropic",
        "claude-x",
        "estimate",
    )
    assert (c["input_tokens"], c["output_tokens"], c["cache_read_tokens"], c["cache_write_tokens"]) == (
        100,
        20,
        1000,
        300,
    )
    claude(g, max_tokens=...)  # without a limit, ours; without a version, the latest
    assert (
        4096 < up.seen[1][2]["max_tokens"] < swarm.ROOM
        and {k.lower(): v for k, v in up.seen[1][1].items()}["anthropic-version"] == "2026-10-21"
    )
    assert ask(g, "/anthropic/v1/messages", model="claude-x")[0] == 200  # the token as Bearer works too
    up.say = messages({**USED, "inference_geo": "us"})  # the workspace may be set to one region
    claude(g)
    assert abs(calls[-1]["cost_usd"] - COST * 1.1) < 1e-9
    # it does not say which cache: the dearer
    up.say = messages({k: v for k, v in USED.items() if k != "cache_creation"})
    claude(g)
    assert abs(calls[-1]["cost_usd"] - COST - 200 * 7.5 / 1e6) < 1e-9


def test_anthropic_streams(gate):
    g, up, calls, _ = gate(say=messages())
    status, text = claude(g, stream=True)
    assert status == 200 and text.count(b"data: ") == 5 and b"event: message_stop" in text
    # the totals at the end, not the sum
    assert abs(calls[0]["cost_usd"] - COST) < 1e-9 and calls[0]["output_tokens"] == 20
    most = lambda: (len(json.dumps(up.seen[-1][2])) * 10 + 50 * 50) / 1e6 * 1.1
    for kw in ({"end": False, "stop": False}, {"end": False}):  # nobody knows how much it wrote
        up.say = messages(**kw)
        claude(g, stream=True)
        assert calls[-1]["cost_source"] == "estimate" and 0.9 * most() < calls[-1]["cost_usd"] <= most()
    up.say = messages(stop=False)
    claude(g, stream=True)
    assert abs(calls[-1]["cost_usd"] - COST) < 1e-9
    assert g.purse.held == {}


def test_what_it_refuses_of_anthropic(gate):
    g, up, calls, full = gate(usd=0.02, say=messages())
    block = lambda b: {"messages": [{"role": "user", "content": [b]}]}
    for body in (
        {"speed": "fast"},
        {"inference_geo": "us"},
        {"container": "c"},
        {"mcp_servers": []},
        {"fallbacks": []},
        {"context_management": {}},
        {"service_tier": "auto"},
        {"max_tokens": 0},
        {"max_tokens": True},
        {"stream": 1},
        {"messages": []},
        {"messages": "x"},
        {"tools": [{"type": "web_search_20250305", "name": "web_search"}]},
        {"tools": [{"type": "bash_20250124", "name": "bash"}]},
        {"tools": [{"name": "x", "input_schema": {}, "allowed_callers": ["code_execution"]}]},
        {"tools": {}},
        {"output_config": {"task_budget": 1}},
        {"output_config": "low"},
        block({"type": "image", "source": {}}),
        block({"type": "document"}),
        block({"type": "server_tool_use"}),
        block({"type": "tool_result", "content": [{"type": "image"}]}),
        {"messages": [{"role": "user", "content": None}]},
        {"system": [{"type": "document"}]},
        {"system": 5},
    ):
        status, d = claude(g, **body)
        assert (status, d["type"], d["error"]["code"]) == (400, "error", "not_possible"), body
    assert claude(g, {"anthropic-beta": "x"})[0] == claude(g, {"anthropic-version": "2023-01-01"})[0] == 400
    assert claude(g, {"x-api-key": "no"})[0] == 401 and claude(g, model="claude-y")[0] == 403
    assert (
        ask(g, "/anthropic/v1/chat/completions")[0]
        == ask(g, "/openai/v1/messages")[0]
        == ask(g, "/anthropic/v1/messages/count_tokens")[0]
        == 404
    )
    assert claude(g, max_tokens=400)[1]["error"]["code"] == "swint_cap"  # 400 * 50 / 1e6 * 1.1 is over the cap
    tool = [{"name": "x", "input_schema": {}}]
    # tools add tokens that are not in the request
    assert claude(g, max_tokens=180)[0] == 200 and claude(g, max_tokens=180, tools=tool)[0] == 402
    assert len(up.seen) == 1 and not full
    up.say = lambda h, b: (
        h.reply(529, {"type": "error", "error": {"type": "overloaded_error", "message": f"busy {KEY}"}}) or True
    )
    status, d = claude(g)
    assert status == 529 and "busy" in d["error"]["message"] and KEY not in json.dumps(d) and len(calls) == 1


def test_an_anthropic_stream_that_breaks_off_early(gate):
    event = lambda d: f"event: {d['type']}\ndata: {json.dumps(d)}\n\n".encode()
    start = event({"type": "message_start", "message": {"usage": {**USED, "output_tokens": 1}}})
    early, last = (
        event({"type": "message_delta", "delta": {"stop_reason": None}, "usage": {"output_tokens": 5}}),
        event({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 20}}),
    )
    g, up, calls, _ = gate()
    for text, whole in (
        (start + early, False),
        (start + early + last, True),
        (start + early + event({"type": "message_stop"}), True),
        (start + event({"type": "message_stop"}), False),
    ):
        up.say = lambda h, b: h.reply(200, text, "text/event-stream") or True
        claude(g, stream=True)
        # otherwise it counts with the most, and no tokens are known
        assert (calls[-1]["output_tokens"] > 0) == whole, text


def test_prices_of_long_prompts_and_of_cache_reads(gate):
    long = {"over": 1000, "input": 20, "output": 100}
    g, up, calls, _ = gate(
        more={
            "anthropic:claude-x": {"input": 10, "output": 50, "cache_read": 0.5, "long": long},
            "openai:gpt": {"input": 1, "output": 2, "cache_read": 0.1},
            "openrouter:lab/small": {"input": 1, "output": 2, "long": {"over": 10, "input": 3, "output": 4}},
        },
        say=messages(),
    )
    claude(g)  # 1,400 tokens with the cache: long. It lists no price for reading there, so a tenth
    assert abs(calls[-1]["cost_usd"] - (100 * 20 + 1000 * 2 + 200 * 25 + 100 * 40 + 20 * 100) / 1e6) < 1e-9
    up.say = messages({**USED, "cache_read_input_tokens": 600})  # exactly 1,000 is not more than 1,000
    claude(g)
    assert abs(calls[-1]["cost_usd"] - (100 * 10 + 600 * 0.5 + 200 * 12.5 + 100 * 20 + 20 * 50) / 1e6) < 1e-9
    up.say, up.cost = None, None
    ask(g, "/openai/v1/chat/completions", model="gpt")
    assert abs(calls[-1]["cost_usd"] - (60 * 1 + 40 * 0.1 + 10 * 2) / 1e6) < 1e-9
    ask(g)
    assert (
        up.seen[-1][2]["provider"]["max_price"] == {"prompt": 3, "completion": 4, "request": 0}
        and abs(calls[-1]["cost_usd"] - (100 * 3 + 10 * 4) / 1e6) < 1e-9
    )
    small, _, _, _ = gate(
        usd=0.02, more={"anthropic:claude-x": {"input": 10, "output": 50, "long": long}}, say=messages()
    )
    # what is set aside knows it too
    assert claude(small, max_tokens=10)[0] == 200 and claude(small, max_tokens=10, system="x" * 1000)[0] == 402


SPENT = {
    "promptTokenCount": 1000,
    "cachedContentTokenCount": 400,
    "candidatesTokenCount": 20,
    "thoughtsTokenCount": 30,
    "toolUsePromptTokenCount": 5,
    "totalTokenCount": 1055,
}
PAID = (605 * 10 + 400 * 1 + 50 * 50) / 1e6


def gemini(g, model="gemini-4-x", stream=False, headers=None, way=None, **body):
    c = http.client.HTTPConnection("127.0.0.1", g.server.server_port, timeout=20)
    c.request(
        "POST",
        f"/google/v1beta/models/{model}:{way or ('streamGenerateContent?alt=sse' if stream else 'generateContent')}",
        json.dumps(
            {
                "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
                "generationConfig": {"maxOutputTokens": 50},
                **body,
            }
        ),
        {"x-goog-api-key": g.token, **(headers or {})},
    )
    r = c.getresponse()
    text = r.read()
    return r.status, (json.loads(text) if r.headers["Content-Type"] == "application/json" else text)


def content(usage=SPENT, end=True):
    def say(h, body):
        one = lambda text, u, **kw: {
            "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "index": 0, **kw}],
            "usageMetadata": u,
        }
        last = {"finishReason": "STOP"} if end else {}
        if "stream" not in h.path:
            h.reply(200, one("hi", usage, **last))
        else:
            h.reply(
                200,
                b"".join(
                    f"data: {json.dumps(d)}\r\n\r\n".encode()
                    for d in (one("h", {**usage, "candidatesTokenCount": 1}), one("i", usage, **last))
                ),
                "text/event-stream",
            )
        return True

    return say


def test_google_and_what_it_costs(gate, monkeypatch):
    monkeypatch.setattr(gateway, "WRITES", "9999-01-01")
    g, up, calls, _ = gate(say=content())
    talk = [
        {"role": "user", "parts": [{"text": "a"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "look", "args": {}}, "thoughtSignature": "s"}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "look", "response": {"x": 1}}}]},
    ]
    status, d = gemini(
        g,
        headers={"X-Swint-Agent": "r-1"},
        contents=talk,
        tools=[{"functionDeclarations": [{"name": "look"}]}],
        systemInstruction={"parts": [{"text": "be brief"}]},
        generationConfig={"thinkingConfig": {"thinkingLevel": "LOW"}},
    )
    path, sent, body = up.seen[0]
    sent = {k.lower(): v for k, v in sent.items()}
    assert (
        status == 200
        and d["candidates"]
        and path == "/models/gemini-4-x:generateContent"
        and sent["x-goog-api-key"] == KEY
        and g.token not in json.dumps([sent, body])
    )
    assert (
        body["contents"] == talk
        and body["generationConfig"]
        == {"thinkingConfig": {"thinkingLevel": "LOW"}, "maxOutputTokens": body["generationConfig"]["maxOutputTokens"]}
        and body["generationConfig"]["maxOutputTokens"] > 4096
    )
    c = calls[0]
    assert abs(c["cost_usd"] - PAID) < 1e-9 and (c["agent"], c["provider"], c["model"], c["cost_source"]) == (
        "r-1",
        "google",
        "gemini-4-x",
        "estimate",
    )
    assert (c["input_tokens"], c["output_tokens"], c["cache_read_tokens"]) == (605, 50, 400)  # thinking is output
    status, text = gemini(g, stream=True)
    assert (
        status == 200
        and text.count(b"data: ") == 2
        and up.seen[-1][0] == "/models/gemini-4-x:streamGenerateContent?alt=sse"
        and abs(calls[-1]["cost_usd"] - PAID) < 1e-9
    )
    up.say = content(end=False)
    gemini(g, stream=True)
    # it broke off: the most it can cost
    assert calls[-1]["cost_usd"] > 50 * 50 / 1e6 and calls[-1]["output_tokens"] == 0
    up.say = lambda h, b: (
        h.reply(
            200,
            b'data: {"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": {"promptTokenCount": 7}}\n\n',
            "text/event-stream",
        )
        or True
    )
    gemini(g, stream=True)
    assert abs(calls[-1]["cost_usd"] - 7 * 10 / 1e6) < 1e-9 and g.purse.held == {}


def test_google_charges_for_what_it_may_write_to_its_cache(gate, monkeypatch):
    monkeypatch.setattr(gateway, "WRITES", "2000-01-01")
    g, up, calls, _ = gate(say=content())
    for kw, extra in (({}, 605 * 2.5 / 1e6), ({"cacheControl": {"mode": "OFF"}}, 0), ({"model": "gemini-3-x"}, 0)):
        gemini(g, **kw)
        assert abs(calls[-1]["cost_usd"] - PAID - extra) < 1e-9, kw


def test_what_it_refuses_of_google(gate):
    g, up, calls, _ = gate(say=content())
    part = lambda p: {"contents": [{"role": "user", "parts": [p]}]}
    for body in (
        {"cachedContent": "cachedContents/x"},
        {"serviceTier": "priority"},
        {"service_tier": "priority"},
        {"tools": [{"googleSearch": {}}]},
        {"tools": [{"google_search": {}}]},
        {"tools": [{"codeExecution": {}}]},
        {"tools": {}},
        {"toolConfig": {"retrievalConfig": {}}},
        {"continuationToken": "x"},
        {"labels": {}},
        {"contents": []},
        {"contents": "x"},
        {"contents": [{"parts": "x"}]},
        {"cacheControl": {"mode": "ON"}},
        part({"inlineData": {}}),
        part({"fileData": {}}),
        part({"toolCall": {}}),
        part({"functionResponse": {"name": "x", "parts": []}}),
        {"generationConfig": {"maxOutputTokens": 0}},
        {"generationConfig": {"max_output_tokens": 9}},
        {"generationConfig": {"candidateCount": 2}},
        {"generationConfig": {"responseModalities": ["IMAGE"]}},
        {"generationConfig": {"speechConfig": {}}},
        {"systemInstruction": {"parts": [{"inlineData": {}}]}},
    ):
        status, d = gemini(g, **body)
        assert (status, d["error"]["code"]) == (400, "not_possible"), body
    for way in (
        "streamGenerateContent",
        "streamGenerateContent?alt=sse&key=x",
        "generateContent?key=x",
        "embedContent",
        "countTokens",
        "batchGenerateContent",
    ):
        assert gemini(g, way=way)[0] == 404, way
    assert (
        gemini(g, model="gemini-9")[0] == 403
        and gemini(g, headers={"x-goog-api-key": "no"})[0] == 401
        and ask(g, "/google/v1/chat/completions")[0] == 404
    )
    assert ask(g, "/openai/v1beta/models/gpt:generateContent", model="gpt")[0] == 404 and not up.seen and not calls
    up.say = lambda h, b: (
        h.reply(
            400,
            {
                "error": {
                    "code": 400,
                    "message": f"API key not valid: {KEY}",
                    "details": [{"reason": "API_KEY_INVALID"}],
                }
            },
        )
        or True
    )
    status, d = gemini(g)
    assert (status, d["error"]["code"]) == (502, "provider_key") and KEY not in json.dumps(d) and not calls


def test_how_an_answer_ended():
    """In the machine's own record, where the provider tells it, whole or as a stream."""
    say = swarm.how_it_ended
    assert say({"choices": [{"finish_reason": "length"}]}, {"completion_tokens_details": {"reasoning_tokens": 9}}) == {
        "finish_reason": "length",
        "reasoning_tokens": 9,
    }
    assert (
        say({"stop_reason": "max_tokens"}, {"output_tokens": 3})
        == say({"type": "message_delta", "delta": {"stop_reason": "max_tokens"}}, None)
        == {"finish_reason": "max_tokens"}
    )
    assert say({"candidates": [{"finishReason": "MAX_TOKENS"}]}, {"thoughtsTokenCount": 4}) == {
        "finish_reason": "MAX_TOKENS",
        "reasoning_tokens": 4,
    }
    for d, u in (
        (None, None),
        ([], []),
        ({"choices": []}, {}),
        ({"choices": [None], "delta": "x"}, {"completion_tokens_details": 3}),
        ({"stop_reason": "<img>"}, {"thoughtsTokenCount": True}),
        ({"choices": [{"finish_reason": {}}]}, {"thoughtsTokenCount": -1}),
    ):
        assert say(d, u) == {}


def test_an_answer_that_is_only_reasoning(gate):
    """Through the gateway as in a run: the program tries once more, and both calls are in the record with how they
    ended."""
    g, up, calls, _ = gate()
    up.say = lambda h, b: (
        h.reply(
            200,
            {
                "choices": [
                    {"message": {"role": "assistant", "content": None, "reasoning": "hm"}, "finish_reason": "length"}
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": b["max_tokens"],
                    "completion_tokens_details": {"reasoning_tokens": b["max_tokens"]},
                    "cost": 0.001,
                },
            },
        )
        or True
    )
    live = swarm.Live(
        {"models": {"openrouter:lab/small": PRICES["openrouter:lab/small"]}},
        g.env(),
        swarm.Purse(1.0, lambda line: None),
        threading.Event(),
    )
    agent = {
        "id": "a",
        "n": 1,
        "model": {"provider": "openrouter", "id": "lab/small", "connection": "openrouter"},
        "harness": "messages-loop",
    }
    swarm.Swarm(
        {
            "name": "s",
            "types": [agent],
            "topology": {"preset": "alone"},
            "schedule": {"mode": "rounds", "rounds": 1, "order": "together"},
        },
        live,
        swarm.NoEvents(),
        threading.Event(),
    ).go()
    tries = [swarm.ROOM, 2 * swarm.ROOM]
    assert [b["max_tokens"] for _, _, b in up.seen] == tries and up.seen[1][2]["reasoning"] == {"effort": "low"}
    assert [(c["finish_reason"], c["reasoning_tokens"], c["output_tokens"]) for c in calls] == [
        ("length", n, n) for n in tries
    ]
    up.say = lambda h, b: (
        h.reply(
            200,
            b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n\ndata: {"choices": [], "usage": '
            b'{"prompt_tokens": 1, "completion_tokens": 2, "cost": 0.001}}\n\ndata: [DONE]\n\n',
            "text/event-stream",
        )
        or True
    )
    ask(g, stream=True)
    until(lambda: len(calls) == 3)
    assert calls[2]["finish_reason"] == "stop" and "reasoning_tokens" not in calls[2]


def test_room_where_the_program_sets_no_limit(gate):
    g, up, calls, _ = gate()  # output costs 2 per million
    free = lambda **kw: ask(
        g, raw=json.dumps({"model": "lab/small", "messages": [{"role": "user", "content": "x"}], **kw})
    )[0]
    assert free() == 200 and up.seen[-1][2]["max_tokens"] == 32_000
    g.models = {**g.models, "openrouter:lab/small": {**g.models["openrouter:lab/small"], "max_output": 8000}}
    assert free() == 200 and up.seen[-1][2]["max_tokens"] == 8000
    g.usd = g.purse.usd = 100
    g.models["openrouter:lab/small"]["max_output"] = 400_000
    assert free() == 200 and up.seen[-1][2]["max_tokens"] == 400_000
    g.usd = g.purse.usd = 0.04 + sum(g.purse.spent.values())  # less is left than 32,000 tokens can cost
    assert free() == 200 and 18_000 < up.seen[-1][2]["max_tokens"] < 20_000
    g.usd = g.purse.usd = 0.001 + sum(g.purse.spent.values())
    n = len(up.seen)
    assert free() == 402 and len(up.seen) == n


TOLD = {
    "input_tokens": 1000,
    "input_tokens_details": {"cached_tokens": 400, "cache_write_tokens": 100},
    "output_tokens": 50,
    "output_tokens_details": {"reasoning_tokens": 30},
}
OWED = (500 * 1 + 100 * 1.25 + 400 * 0.1 + 50 * 2) / 1e6
CHEAP = {"openai:gpt": {"input": 1, "output": 2, "cache_read": 0.1}}


def gpt(g, path="/openai/v1/responses", **body):
    c = http.client.HTTPConnection("127.0.0.1", g.server.server_port, timeout=20)
    c.request(
        "POST",
        path,
        json.dumps({"model": "gpt", "input": "hello", "max_output_tokens": 50, **body}),
        {"Authorization": f"Bearer {g.token}", "X-Swint-Agent": "r-1"},
    )
    r = c.getresponse()
    text = r.read()
    return r.status, json.loads(text) if r.headers["Content-Type"] == "application/json" else text


def responses(usage=TOLD, last="response.completed", status="completed"):
    def say(h, body):
        whole = {
            "object": "response",
            "status": status,
            "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
            "output": [],
            "usage": usage,
        }
        event = lambda d: f"event: {d['type']}\ndata: {json.dumps(d)}\n\n".encode()  # noqa: E731
        if body.get("stream"):
            h.reply(
                200,
                event({"type": "response.created", "response": {**whole, "status": "in_progress", "usage": None}})
                + event({"type": "response.output_text.delta", "delta": "hi"})
                + (event({"type": last, "response": whole}) if last else b""),
                "text/event-stream",
            )
        else:
            h.reply(200, whole)
        return True

    return say


def test_openai_responses_and_what_they_cost(gate):
    g, up, calls, _ = gate(more=CHEAP, say=responses())
    talk = [
        {"role": "developer", "content": "be brief"},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "a"}]},
        {"type": "reasoning", "id": "rs", "summary": [], "encrypted_content": "x"},
        {"type": "function_call", "call_id": "c", "name": "look", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c", "output": "b"},
    ]
    tool = {"type": "function", "name": "look", "parameters": {"type": "object"}, "strict": False}
    status, _ = gpt(g, input=talk, tools=[tool], reasoning={"effort": "low"}, include=["reasoning.encrypted_content"])
    path, sent, body = up.seen[0]
    assert (
        status == 200
        and path == "/responses"
        and sent["Authorization"] == f"Bearer {KEY}"
        and "X-Swint-Agent" not in sent
    )
    assert (
        body["input"] == talk
        and body["store"] is False
        and body["service_tier"] == "default"
        and g.token not in json.dumps([sent, body])
    )
    c = calls[0]
    assert abs(c["cost_usd"] - OWED) < 1e-12 and (
        c["agent"],
        c["provider"],
        c["cost_source"],
        c["finish_reason"],
        c["reasoning_tokens"],
    ) == ("r-1", "openai", "estimate", "completed", 30)
    assert (c["input_tokens"], c["output_tokens"], c["cache_read_tokens"], c["cache_write_tokens"]) == (
        500,
        50,
        400,
        100,
    )
    up.say = responses(None)  # it doesn't say: the most it can cost
    gpt(g)
    size = len(json.dumps({"model": "gpt", "input": "hello", "max_output_tokens": 50}))
    assert calls[-1]["cost_source"] == "estimate" and abs(calls[-1]["cost_usd"] - (size * 1.25 + 50 * 2) / 1e6) < 1e-9
    up.say, up.cost = None, None  # in the older format the project's tier does not count either
    ask(g, "/openai/v1/chat/completions", model="gpt")
    assert up.seen[-1][2]["service_tier"] == "default"


def test_openai_streams(gate):
    g, up, calls, _ = gate(more=CHEAP, say=responses())
    status, text = gpt(g, stream=True)
    assert (
        status == 200
        and text.count(b"data: ") == 3
        and abs(calls[0]["cost_usd"] - OWED) < 1e-12
        and calls[0]["finish_reason"] == "completed"
    )
    up.say = responses(last="response.incomplete", status="incomplete")
    gpt(g, stream=True)
    assert abs(calls[1]["cost_usd"] - OWED) < 1e-12 and (calls[1]["finish_reason"], calls[1]["reasoning_tokens"]) == (
        "max_output_tokens",
        30,
    )
    for how in (responses(last=None), responses(None, "response.failed", "failed")):  # nobody knows how much it wrote
        up.say = how
        gpt(g, stream=True)
        assert calls[-1]["output_tokens"] == 0 and calls[-1]["cost_usd"] > 50 * 2 / 1e6
    assert g.purse.held == {}


def test_what_it_refuses_of_openai(gate):
    g, up, calls, _ = gate(more=CHEAP, say=responses())
    item = lambda x: {"input": [x]}  # noqa: E731
    for body in (
        {"store": True},
        {"previous_response_id": "resp_1"},
        {"conversation": "conv_1"},
        {"background": True},
        {"prompt": {"id": "p"}},
        {"context_management": []},
        {"max_tool_calls": 1},
        {"service_tier": "fast"},
        {"service_tier": "auto"},
        {"reasoning": {"mode": "pro"}},
        {"reasoning": {"experimental": {}}},
        {"prompt_cache_options": {"ttl": "12h"}},
        {"include": ["file_search_call.results"]},
        {"max_output_tokens": 0},
        {"max_output_tokens": True},
        {"stream": 1},
        {"input": []},
        {"input": 5},
        {"input": ["x"]},
        {"instructions": ["x"]},
        {"tools": {}},
        {"tools": [{"type": "web_search"}]},
        {"tools": [{"type": "mcp"}]},
        {"tools": [{"type": "function", "name": "x", "allowed_callers": ["code"]}]},
        item({"type": "item_reference", "id": "x"}),
        item({"type": "web_search_call"}),
        item({"role": "user", "content": [{"type": "input_image"}]}),
        item({"role": "user", "content": [{"type": "input_file"}]}),
        item({"type": "function_call_output", "call_id": "c", "output": [{"type": "input_image"}]}),
    ):
        status, d = gpt(g, **body)
        assert (status, d["error"]["code"]) == (400, "not_possible"), body
    assert (
        gpt(g, "/openrouter/v1/responses")[0] == gpt(g, "/anthropic/v1/responses")[0] == 404 and up.seen == [] == calls
    )
