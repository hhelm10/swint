import io
import json
import urllib.error

import pytest

from swint import claude_code, cli, client, watch


def test_unstorable_text_is_replaced_before_sending(monkeypatch):
    sent = []

    class Opener:
        def open(self, req, timeout):
            sent.append(json.loads(req.data))
            raise OSError

    t = client.Transport("https://x", "k", interval=0.01)
    t.opener = Opener()
    try:
        t.post(
            {
                "events": [
                    {
                        "payload": {
                            "k\x00": "a\x00b",
                            "l": ["\ud800", "\U0001f600", "\\u0000"],
                            "n": float("inf"),
                            "i": 3,
                        }
                    }
                ]
            }
        )
    except OSError:
        pass
    t.close()
    assert sent[0]["events"][0]["payload"] == {
        "k\ufffd": "a\ufffdb",
        "l": ["\ufffd", "\U0001f600", "\\u0000"],
        "n": None,
        "i": 3,
    }


class Server:
    """Answers with 500 for any batch containing a poison event, 200 otherwise; or with `status` for all."""

    def __init__(self, status=None):
        self.status, self.calls, self.stored = status, 0, []

    def open(self, req, timeout):
        self.calls += 1
        texts = [e["payload"].get("text") for e in json.loads(req.data)["events"]]
        status = self.status or (500 if "poison" in texts else 200)
        if status == "down":
            raise urllib.error.URLError(ConnectionRefusedError())
        if status != 200:
            raise urllib.error.HTTPError(req.full_url, status, "", {}, io.BytesIO(b"no"))
        self.stored += texts
        return io.BytesIO(b'{"accepted": 1}')


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "SPOOL", tmp_path / "spool")
    monkeypatch.setattr(cli, "SPOOL", tmp_path / "spool")
    made = []

    def make(status=None):
        t = client.Transport("https://x", "k", interval=0.01)
        t.close()  # only send() is under test, not the thread
        t.opener = Server(status)
        made.append(t)
        return t

    monkeypatch.setattr("time.sleep", lambda s: None)
    return make


BODY = {"run": {"id": "r"}, "agents": [], "events": [{"payload": {"text": "x"}}]}


def test_errors_say_what_happened(setup):
    with pytest.raises(client.ServerError, match="HTTP 503"):
        setup(503).send(BODY)
    for status, text in (("down", "unreachable"), (429, "HTTP 429")):
        with pytest.raises(ConnectionError, match=text) as e:
            setup(status).send(BODY)
        assert not isinstance(e.value, client.ServerError)  # these wait and retry, nothing is set aside


def test_it_waits_as_long_as_swint_asks(setup, monkeypatch):
    class Busy(Server):
        def open(self, req, timeout):
            self.calls += 1
            if self.calls <= 2:
                raise urllib.error.HTTPError(req.full_url, 429, "", {"Retry-After": "3"}, io.BytesIO(b"rate limited"))
            return super().open(req, timeout)

    slept = []
    t = setup()
    t.opener = Busy()
    monkeypatch.setattr("time.sleep", slept.append)
    assert t.send(BODY) == {"accepted": 1} and slept == [3, 3]  # not 0.5 and 1, its own pauses

    def e(v):
        return urllib.error.HTTPError("https://x", 429, "", {} if v is None else {"Retry-After": v}, io.BytesIO(b""))

    assert [
        client.retry_after(e(v)) for v in ("1", "3", None, "soon", "-1", "Wed, 21 Oct 2026 07:28:00 GMT", "9999")
    ] == [1, 3, 0, 0, 0, 0, 60]
    assert client.retry_after(OSError()) == 0


def test_a_poison_batch_is_set_aside_and_flushed_later(setup, tmp_path, monkeypatch, capsys):
    path = tmp_path / "s.jsonl"
    path.write_text(
        "".join(
            json.dumps(
                {
                    "type": "user",
                    "uuid": f"u{i}",
                    "sessionId": "s",
                    "timestamp": f"2026-12-18T00:00:0{i}Z",
                    "message": {"content": t},
                }
            )
            + "\n"
            for i, t in enumerate(["one", "poison", "three"])
        )
    )
    t, logs, offsets = setup(), [], {}
    assert claude_code.sync(path, t, batch=1, offsets=offsets, log=logs.append) == 2
    assert t.opener.stored == ["one", "three"] and t.opener.calls == 2 + 5
    assert "HTTP 500" in logs[0] and offsets[str(path)] == path.stat().st_size
    files = list((tmp_path / "spool").iterdir())
    assert len(files) == 1 and files[0].stat().st_mode & 0o777 == 0o600

    monkeypatch.setattr(cli, "transport", lambda: t)
    with pytest.raises(SystemExit):
        cli.main(["flush"])  # still poisoned: kept, and not reported as sent
    assert "Sent 0 of 1" in capsys.readouterr().out and files[0].exists()
    t.opener.status = 200
    cli.main(["flush"])
    assert "Sent 1 of 1" in capsys.readouterr().out and not files[0].exists() and t.opener.stored[-1] == "poison"


def test_a_live_watch_sets_a_batch_aside_where_it_was_going(setup, tmp_path, monkeypatch, capsys):
    """Through Watching, as a live watch sends, while swint answers 5xx."""
    path = tmp_path / "s.jsonl"
    line = {"type": "user", "uuid": "u0", "sessionId": "s", "timestamp": "2026-12-18T00:00:00Z"}
    path.write_text(json.dumps({**line, "message": {"content": "poison"}}) + "\n")
    t, logs = setup(), []
    assert claude_code.sync(path, watch.Watching(t), batch=1, log=logs.append) == 0
    (kept,) = (tmp_path / "spool").iterdir()
    assert "HTTP 500" in logs[0] and json.loads(kept.read_text())["to"] == client.destination(t)
    t.opener.status = 200
    monkeypatch.setattr(cli, "transport", lambda: t)
    cli.main(["flush"])
    assert "Sent 1 of 1" in capsys.readouterr().out and not kept.exists()


def test_flush_sends_only_where_a_batch_was_going(setup, tmp_path, monkeypatch, capsys):
    """A batch set aside for one swint or key is not sent to another, nor one that didn't note where, unless asked."""
    t = setup()
    t.opener.status = 200
    monkeypatch.setattr(cli, "transport", lambda: t)
    other = type("T", (), {"url": "https://elsewhere.example/api", "key": "swint_mzzz_secret"})()
    mine, theirs = (
        client.spool({"run": {"id": "a"}, "events": []}, t),
        client.spool({"run": {"id": "b"}, "events": []}, other),
    )
    old = client.SPOOL / "0old.json"
    old.write_text(json.dumps({"run": {"id": "c"}, "events": []}))  # from before swint noted where
    assert "secret" not in theirs.read_text() and "elsewhere.example/api mzzz" in theirs.read_text()
    with pytest.raises(SystemExit):
        cli.main(["flush"])
    out = capsys.readouterr()
    assert "Sent 1 of 3" in out.out and not mine.exists() and theirs.exists() and old.exists()
    assert "was meant for another server or key" in out.err and "does not say which server it is for" in out.err
    cli.main(["flush", "--anywhere"])
    assert "Sent 2 of 2" in capsys.readouterr().out and not theirs.exists() and not old.exists()


def test_flush_keeps_a_file_it_cannot_read(setup, monkeypatch, capsys):
    t = setup()
    t.opener.status = 200
    monkeypatch.setattr(cli, "transport", lambda: t)
    good = client.spool({"run": {"id": "a"}, "events": []}, t)
    bad = [client.SPOOL / "0cut.json", client.SPOOL / "0list.json", client.SPOOL / "0half.json"]
    for f, text in zip(bad, ['{"spooled": 1, "to"', "[]", '{"spooled": 1, "to": null}']):
        f.write_text(text)
    with pytest.raises(SystemExit):
        cli.main(["flush"])
    out = capsys.readouterr()
    assert "Sent 1 of 4" in out.out and not good.exists() and all(f.exists() for f in bad)
    assert all(f"kept {f}: not readable" in out.err for f in bad)


def test_a_broker_sends_exact_edges_and_memory(monkeypatch):
    sent = []

    class Opener:
        def open(self, req, timeout):
            sent.append(json.loads(req.data))
            return io.BytesIO(b"{}")

    t = client.Transport("https://x", "k", interval=0.01)
    t.opener = Opener()
    run = client.Run(t, id="r", capture="full", mode="replay", replay_of="rec-1")
    a, b = run.agent("a"), run.agent("b")
    w = a.write("notes", "k", "v", version="2", replaces="1")
    r = b.read("notes", "k", version="2")
    e = run.edge("shares-store", "a", "b", store="notes", key="k", version="2", evidence=w, receipt=r)
    t.close()
    events = [x for s in sent for x in s["events"]]
    assert [(x["kind"], x["agent_id"], x["payload"]["version"]) for x in events] == [
        ("memory_write", "a", "2"),
        ("memory_read", "b", "2"),
    ]
    assert events[0]["payload"]["replaces"] == "1" and events[1]["payload"]["value"] is None
    assert all((s["run"]["mode"], s["run"]["replay_of"]) == ("replay", "rec-1") for s in sent)
    (edge,) = [x for s in sent for x in s.get("exact_edges", [])]
    assert {k: edge[k] for k in ("id", "kind", "from", "to", "store", "version", "evidence", "receipt")} == {
        "id": e,
        "kind": "shares-store",
        "from": "a",
        "to": "b",
        "store": "notes",
        "version": "2",
        "evidence": w,
        "receipt": r,
    }


def test_a_batch_that_is_too_large_goes_in_several(monkeypatch):
    sent = []
    monkeypatch.setattr(client.Transport, "post", lambda self, b: sent.append(b) or {"inserted": 1})
    t = client.Transport("https://x", "k", interval=0.01)
    body = {
        "run": {"id": "r"},
        "agents": [{"id": "a"}],
        "events": [{"id": str(i), "payload": {"text": "x" * 50_000}} for i in range(150)],
        "exact_edges": [{"id": "e"}],
        "heartbeat": True,
    }
    assert t.send(body) == {"inserted": 1}
    t.close()
    assert [e["id"] for b in sent for e in b["events"]] == [str(i) for i in range(150)] and all(
        len(json.dumps(b)) < 4 * 1024 * 1024 for b in sent
    )
    assert (
        len(sent) == 4
        and [b.get("exact_edges") for b in sent] == [None, None, None, [{"id": "e"}]]
        and all(b["agents"] and b["heartbeat"] for b in sent)
    )


def test_every_id_is_a_ulid_whatever_the_time():
    import re

    for ts in (0, 1_800_000_000, -1, -(10**12), 2**48 / 1000 + 5, 10**18):
        assert re.fullmatch(r"[0-7][0-9A-HJKMNP-TV-Z]{25}", client.ulid(ts)), ts
    assert client.ulid(-1, 0) == "0" * 26 and client.ulid(10**18, 0) == "7ZZZZZZZZZ" + "0" * 16


def test_an_answer_longer_than_any_of_swint_is_not_read_into_memory(setup):
    """Whoever took over the API could answer with gigabytes; the client reads one byte more than it takes."""

    class Endless:
        asked = []

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, n=-1):
            self.asked.append(n)
            return b" " * (n if n > 0 else 10**9)

    with pytest.raises(ValueError, match="longer than"):
        client.answer(Endless())
    assert Endless.asked == [client.MOST + 1]
    Endless.asked.clear()
    assert client.answer(io.BytesIO(b'{"ok": true}')) == {"ok": True}

    class Huge(Server):
        def open(self, req, timeout):
            return Endless()

    t = setup()
    t.opener = Huge()
    # tried again, as an answer that is no JSON was, and nothing is set aside
    with pytest.raises(ConnectionError, match="not understood"):
        t.send(BODY)
    assert Endless.asked == [client.MOST + 1] * 5 and not t.failed


def test_what_your_own_code_logs_is_redacted_however_it_is_logged():
    """`output` and `tool_call` were redacted, but not `log`, `state`, `finish`, the extra fields of `message` and
    `model_call`, nor the run's name and config."""
    import queue

    secret = "TOKEN=abcdefgh12345678"

    class Here:
        q = queue.Queue()

        def close(self):
            pass

    run = client.Run(Here(), name=f"try {secret}", config={"env": secret})
    a = run.agent("a1", name=secret)
    a.log("output", {"text": secret, "deep": [{"x": secret}]})
    a.state("failed", error=secret)
    a.message("a2", "hello", note=secret)
    a.model_call("m", error=secret)
    run.edge("messages", "a1", "a2", evidence=secret)
    a.output(secret)
    run.finish("failed", why=secret)
    sent = []
    while not Here.q.empty():
        sent.append(Here.q.get())
    text = json.dumps(sent, default=str)
    assert sent and "abcdefgh12345678" not in text and text.count("[redacted:assigned:") >= 9
    full = client.Run(Here(), capture="full")
    full.agent("a1").log("output", {"text": secret})
    assert secret in json.dumps([Here.q.get() for _ in range(2)], default=str)  # as it says: full sends the secrets


def test_metadata_sends_no_text_of_a_payload_however_it_is_logged():
    """With capture metadata the extra fields and `log` sent their texts, redacted. Only lengths go now, and the names
    of things."""
    import queue

    class Here:
        q = queue.Queue()

        def close(self):
            pass

    run = client.Run(Here(), capture="metadata")
    a = run.agent("a1")
    a.log("output", {"text": "private words", "deep": [{"x": "private words"}], "n": 3})
    a.state("failed", error="private words")
    a.message("a2", "private words", note="private words")
    a.model_call("claude-x", error="private words", stop_reason="end_turn")
    a.tool_call("Bash", {"command": "private words"}, call_id="c1")
    a.write("notes", "k", "private words", version=2)
    run.finish("failed", why="private words")
    sent = [Here.q.get() for _ in range(Here.q.qsize())]
    p = [s[2]["payload"] for s in sent if s[2]]
    assert "private" not in json.dumps(sent, default=str)
    assert p[0] == {"text": {"chars": 13}, "deep": [{"x": {"chars": 13}}], "n": 3}
    assert p[1] == {"state": "failed", "error": {"chars": 13}}
    assert p[2] == {"to": "a2", "text": {"chars": 13}, "note": {"chars": 13}}
    assert (
        p[3]["model"] == "claude-x"
        and p[3]["stop_reason"] == "end_turn"
        and p[3]["error"] == {"chars": 13}
        and p[3]["input_tokens"] == 0
    )
    assert p[4] == {"tool": "Bash", "input": {"chars": 28}, "call_id": "c1"}
    assert p[5] == {"store": "notes", "key": "k", "value": {"chars": 13}, "version": 2}
    assert p[6] == {"state": "failed", "why": {"chars": 13}}
