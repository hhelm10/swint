"""OpenCode: reading a session from a stand-in for OpenCode's server, made from what OpenCode 2.6.4 answered
(tests/vectors/opencode)."""

import ast
import base64
import copy
import json
import os
import re
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from swint import cli, offsets, opencode as O, watch

VECTOR = json.loads((Path(__file__).parent / "vectors" / "opencode" / "session.json").read_text())
MAIN, KID = (s["id"] for s in VECTOR["sessions"])
PASSWORD = "pw-" + "Zq8" * 14  # what a password of OpenCode looks like: 43 characters
AUTH = "Basic " + base64.b64encode(f"opencode:{PASSWORD}".encode()).decode()


class OpenCode:
    """Answers as OpenCode's server does, and notes every request."""

    def __init__(self, sessions=None, messages=None, page=200):
        self.sessions, self.msgs, self.page = (
            sessions or copy.deepcopy(VECTOR["sessions"]),
            messages or copy.deepcopy(VECTOR["messages"]),
            page,
        )
        self.keeps = True  # whether it keeps the metadata of a prompt
        self.requests, self.status, self.location, self.posted, self.busy, self.pages, self.stuck = (
            [],
            None,
            None,
            [],
            set(),
            0,
            None,
        )
        oc = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, code, body=None, headers=()):
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(code)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                oc.requests.append(("GET", self.path, self.headers.get("Authorization")))
                if self.headers.get("Authorization") != AUTH:
                    return self.answer(401, {"error": "no"})
                if oc.status:
                    return self.answer(oc.status, {"error": "no"}, [("Location", oc.location)] if oc.location else ())
                u = urlsplit(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                parts = u.path.strip("/").split("/")
                if parts == ["api", "session"]:
                    rows = (
                        [s for s in oc.sessions if s.get("parentID") == q.get("parentID")]
                        if "parentID" in q
                        else oc.sessions
                    )
                    return self.answer(200, oc.paged(rows, q))
                if len(parts) == 3 and parts[:2] == ["api", "session"]:
                    s = next((s for s in oc.sessions if s["id"] == parts[2]), None)
                    return self.answer(200, {"data": s}) if s else self.answer(404, {"error": "not found"})
                if len(parts) == 4 and parts[3] == "message" and parts[2] in oc.msgs:
                    page = oc.listed(oc.msgs[parts[2]], q)
                    return self.answer(200, page) if page else self.answer(400, {"error": "Invalid cursor"})
                self.answer(404, {"error": "not found"})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"null")
                oc.requests.append(("POST", self.path, self.headers.get("Authorization")))
                oc.posted.append((self.path, body))
                if self.headers.get("Authorization") != AUTH:
                    return self.answer(401, {"error": "no"})
                parts = urlsplit(self.path).path.strip("/").split("/")
                if len(parts) == 4 and parts[3] == "prompt" and parts[2] in oc.msgs:
                    if not any(m["id"] == body["id"] for m in oc.msgs[parts[2]]):  # the same id again adds nothing
                        m = {"id": body["id"], "time": {"created": 1797713399000}, "type": "user", "text": body["text"]}
                        oc.msgs[parts[2]].append({**m, "metadata": body.get("metadata")} if oc.keeps else m)
                    return self.answer(
                        200, {"data": {"id": body["id"], "sessionID": parts[2], "type": "user", "payload": body}}
                    )
                if len(parts) == 4 and parts[3] == "interrupt" and parts[2] in oc.msgs:
                    return self.answer(200, {"interrupted": parts[2] in oc.busy})
                self.answer(404)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.port = self.http.server_address[1]

    def paged(self, rows, q):
        at = int(q.get("cursor", "0"))
        n = min(int(q.get("limit", self.page)), self.page)
        return {"data": rows[at : at + n], "cursor": {"next": str(at + n) if at + n < len(rows) else None}}

    def listed(self, rows, q):
        """Messages as OpenCode 2.6.4 lists them: in the order they came (time.created), with cursors that name the
        message to go on after."""
        if "cursor" in q:
            try:
                c = json.loads(base64.urlsafe_b64decode(q["cursor"] + "=" * (-len(q["cursor"]) % 4)))
                order = c["order"]
            except (ValueError, KeyError, TypeError):
                return None
        else:
            c, order = None, q.get("order", "desc")
        rows = sorted(
            rows, key=lambda m: ((m.get("time") or {}).get("created", 0), str(m["id"])), reverse=order == "desc"
        )
        ids = [m["id"] for m in rows]
        if c and c["id"] not in ids:
            return None
        at = ids.index(c["id"]) + 1 if c else 0
        n = min(int(q.get("limit", self.page)), self.page)
        page = rows[at : at + n]
        self.pages += 1
        nxt = self.stuck or (
            base64.urlsafe_b64encode(json.dumps({"id": page[-1]["id"], "order": order, "direction": "next"}).encode())
            .decode()
            .rstrip("=")
            if page
            else None
        )
        return {"data": page, "cursor": {"previous": None, "next": nxt}}

    def close(self):
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "state" / "opencode").mkdir(parents=True)
    return tmp_path / "state" / "opencode" / "service.json"


def register(path, port, mode=0o600, **more):
    path.write_text(
        json.dumps(
            {"id": "x", "version": "2.6.4", "url": f"http://127.0.0.1:{port}", "pid": 1, "password": PASSWORD, **more}
        )
    )
    os.chmod(path, mode)


@pytest.fixture
def oc(state):
    s = OpenCode()
    register(state, s.port)
    yield s
    s.close()


class Kept:
    failed = []

    def __init__(self):
        self.bodies = []

    def send(self, body):
        self.bodies.append(json.loads(json.dumps(body)))
        return {}

    def events(self):
        return [e for b in self.bodies for e in b["events"]]


# ---------- the password and the calls


def proc(tmp_path, port, uid, addr="0100007F", name="tcp"):
    """A /proc/net file in which `uid` listens on that port."""
    head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    p = tmp_path / name
    p.write_text(
        head + f"   0: {addr}:{port:04X} 00000000:0000 0A 00000000:00000000 00:00000000 00000000 {uid:>5}        0 1 1 "
        "0 100 0 0 10 0\n"
    )
    return str(p)


@pytest.mark.skipif(not os.path.exists("/proc/net/tcp"), reason="Linux only")
def test_the_port_is_checked_on_linux(oc):
    assert O.listeners("127.0.0.1", oc.port) == {os.getuid()}


def test_a_port_of_another_user_gets_no_password(oc, tmp_path, monkeypatch):
    """If OpenCode's server has stopped and service.json stays, another user could listen on that port and take the
    password."""
    real = dict(O.NET)
    for addr, name in (
        ("0100007F", "tcp"),
        ("00000000", "tcp"),
        ("0000000000000000FFFF00000100007F", "tcp6"),
        ("0" * 32, "tcp6"),
    ):
        monkeypatch.setattr(O, "NET", {proc(tmp_path, oc.port, os.getuid() + 1, addr, name): real[f"/proc/net/{name}"]})
        with pytest.raises(O.Unknown, match="another user of this machine listens on 127.0.0.1:.*start it again"):
            O.sync(O.place() / MAIN, Kept())
    assert oc.requests == []  # the password went nowhere
    monkeypatch.setattr(
        O,
        "NET",
        {
            proc(tmp_path, oc.port + 1, os.getuid() + 1): real["/proc/net/tcp"],
            proc(tmp_path, oc.port, os.getuid() + 1, "0100007E", "x"): real["/proc/net/tcp"],
        },
    )
    O.sync(O.place() / MAIN, Kept())  # another port, another address: nobody seen there, so it goes on


def test_where_the_port_cannot_be_checked_the_watch_goes_on(oc, tmp_path, monkeypatch):
    monkeypatch.setattr(O, "NET", {str(tmp_path / "none"): O.NET["/proc/net/tcp"]})  # as on macOS
    kept = Kept()
    O.sync(O.place() / MAIN, kept)
    assert kept.events() and oc.requests


def test_the_calls_are_a_fixed_list():
    assert O.CALLS == {
        ("GET", "/api/session"),
        ("GET", "/api/session/{id}"),
        ("GET", "/api/session/{id}/message"),
        ("POST", "/api/session/{id}/prompt"),
        ("POST", "/api/session/{id}/interrupt"),
    }
    tree = ast.parse(Path(O.__file__).read_text())
    paths = {
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.startswith("/api/")
    }
    assert paths == {p for _, p in O.CALLS}  # no other address is written anywhere in the module
    server = O.Server("127.0.0.1", 9, (2, 6, 4), "Basic x")
    for method, path in (
        ("POST", "/api/session"),
        ("GET", "/api/session/{id}/permission"),
        ("DELETE", "/api/session/{id}/inbox/{id}"),
        ("POST", "/api/session/{id}/prompt"),
        ("POST", "/api/session/{id}/permission/{id}/reply"),
    ):
        with pytest.raises(ValueError):
            server._call(method, path, MAIN)
    with pytest.raises(ValueError):
        server._call("GET", "/api/session/{id}", "../config")
    with pytest.raises(ValueError):
        server._call("GET", "/api/session", query={"directory": "/"})


def test_every_request_of_a_watch_is_one_of_the_calls(oc):
    O.sync(O.place() / MAIN, Kept())
    assert oc.requests and {m for m, _, _ in oc.requests} == {"GET"}  # reading writes nothing
    for method, path, auth in oc.requests:
        template = re.sub(r"/ses_[0-9A-Za-z]+", "/{id}", urlsplit(path).path)
        assert (method, template) in O.CALLS
        assert auth == AUTH


def test_the_password_goes_nowhere_else(oc, capsys, monkeypatch):
    kept = Kept()
    O.sync(O.place() / MAIN, kept, log=print)
    monkeypatch.setattr("sys.argv", ["swint"])
    cli.main(["-t", "opencode", "--dry-run", MAIN])
    out = capsys.readouterr()
    server = O.Server.open()
    assert PASSWORD not in json.dumps(kept.bodies) + out.out + out.err + repr(server) + str(O._known)
    assert not hasattr(server, "__dict__")  # only the four slots, and repr shows none of the password
    oc.status = 500
    with pytest.raises(O.Unknown) as e:
        server.session(MAIN)
    assert PASSWORD not in str(e.value)
    oc.close()
    with pytest.raises(ConnectionError) as e:
        server.session(MAIN)
    assert PASSWORD not in str(e.value)


def test_no_redirect_is_followed(oc):
    other = OpenCode()
    oc.status, oc.location = 302, f"http://127.0.0.1:{other.port}/api/session"
    with pytest.raises(O.Unknown, match="302"):
        O.Server.open().sessions()
    assert other.requests == []
    other.close()


def test_no_proxy_from_the_environment(oc, monkeypatch):
    proxy = OpenCode()
    for k in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(k, f"http://127.0.0.1:{proxy.port}")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    assert O.Server.open().sessions()
    assert proxy.requests == [] and oc.requests
    proxy.close()


# ---------- service.json


def test_a_missing_file_is_said_plainly(state):
    with pytest.raises(O.Unknown, match="isn't running: there is no"):
        O.Server.open()
    assert O.sessions() == []


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660, 0o602])
def test_a_file_that_others_can_read_is_not_used_nor_changed(state, mode, capsys):
    register(state, 9, mode)
    with pytest.raises(O.Unknown, match="other users") as e:
        O.Server.open()
    assert PASSWORD not in str(e.value) and stat.S_IMODE(state.stat().st_mode) == mode
    assert O.sessions() == [] and "other users" in capsys.readouterr().err
    assert stat.S_IMODE(state.stat().st_mode) == mode


def test_a_link_is_not_followed(state, tmp_path):
    real = tmp_path / "elsewhere.json"
    register(real, 9)
    state.symlink_to(real)
    with pytest.raises(O.Unknown):
        O.Server.open()


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:4000",
        "http://192.0.2.7:4000",
        "http://example.com:4000",
        "http://127.0.0.1",
        "http://u:p@127.0.0.1:4000",
        "http://127.0.0.1:4000/x",
        "http://127.0.0.1.example.com:4000",
    ],
)
def test_only_this_machine(state, url):
    register(state, 9, url=url)
    with pytest.raises(O.Unknown, match="not on this machine"):
        O.Server.open()


@pytest.mark.parametrize(
    "version,ok", [("2.6.4", True), ("2.7.0", "newer"), ("2.6.3", False), ("3.0.0", False), ("1.9.9", False)]
)
def test_versions(state, version, ok):
    register(state, 9, version=version)
    said = []
    if ok:
        O.check(O.Server.open(), said.append)
        assert bool(said) == (ok == "newer")
    else:
        with pytest.raises(O.Unknown, match="2.6.4"):
            O.check(O.Server.open(), said.append)


# ---------- what is sent


def test_a_session_with_a_subagent(oc):
    kept = Kept()
    O.sync(O.place() / MAIN, kept)
    ev = kept.events()
    body = kept.bodies[0]
    assert body["run"]["id"] == f"opencode-{MAIN}" and body["run"]["config"]["cwd"] == "/home/user/work/oc"
    kinds = [e["kind"] for e in ev]
    assert kinds.count("tool_call") == kinds.count("tool_result") == 6 and kinds.count("model_call") == 12
    said = [e["payload"] for e in ev if e["kind"] == "message" and e["payload"]["from"] == "operator"]
    assert [p["text"] for p in said if "via" not in p] == ["hello", "TOOLS 4", "TOOLS 20", "SUB"]
    # one that swint gave as a synthetic message, before it gave them as prompts
    (given,) = [p for p in said if "via" in p]
    assert given["via"] == "console" and not given["meta"] and given["text"].endswith("look at tides")
    agents = {a["id"]: a for b in kept.bodies for a in b["agents"]}
    kid = agents[f"agent-{KID}"]
    assert (
        kid["parent_id"] == "main"
        and kid["name"] == "general"
        and kid["task"] == "Just say hello"
        and kid["spawned_by"].startswith(MAIN)
    )
    told = [e["payload"] for e in ev if e["agent_id"] == f"agent-{KID}" and e["kind"] == "message"]
    assert told == [{"from": "agent", "meta": False, "text": "Just say hello"}]
    back = [e["payload"] for e in ev if e["kind"] == "message" and e["payload"].get("via") == "subagent"]
    assert back == [{"from": "subagent general", "via": "subagent", "meta": False, "text": "Done after 0 calls."}]
    synthetic = [e["payload"] for e in ev if e["kind"] == "message" and e["payload"]["from"] == "opencode"]
    assert all(p["meta"] for p in synthetic) and len(synthetic) == 1  # never taken for the person
    calls = [e["payload"] for e in ev if e["kind"] == "model_call"]
    assert (
        {c["model"] for c in calls} == {"standin/stand-in"}
        and calls[0]["input_tokens"] == 234
        and calls[0]["cache_read_tokens"] == 1000
    )
    assert [e["payload"]["subtype"] for e in ev if e["kind"] == "annotation"] == ["model_error", "turn_interrupted"]
    assert [e["ts"] for e in ev] == sorted(e["ts"] for e in ev)


def test_reading_twice_sends_nothing_twice(oc):
    a, b = Kept(), Kept()
    O.sync(O.place() / MAIN, a)
    O.sync(O.place() / MAIN, b)
    assert [e["id"] for e in a.events()] == [e["id"] for e in b.events()]


def test_paged_and_resumed(state):
    s = OpenCode(page=3)  # every list comes in pages of 3
    register(state, s.port)
    whole, offsets = Kept(), {}
    O.sync(O.place() / MAIN, whole, offsets=offsets)
    last = {x: max(VECTOR["messages"][x], key=lambda m: (m["time"]["created"], m["id"]))["id"] for x in (MAIN, KID)}
    assert len(whole.events()) == 40 and offsets == {str(O.place() / x): {"after": last[x]} for x in (MAIN, KID)}
    again = Kept()
    O.sync(O.place() / MAIN, again, offsets=offsets)  # goes on after the last message, which yields nothing new
    assert again.events() == []
    s.close()


def test_a_message_that_came_late_is_not_missed(state):
    """OpenCode lists messages as they came, and one from the inbox has an older id than those before it. Going by ids
    lost it."""
    msgs = copy.deepcopy(VECTOR["messages"])
    s = OpenCode(messages=msgs)
    register(state, s.port)
    offsets = {}
    O.sync(O.place() / MAIN, Kept(), offsets=offsets)
    first = min(m["id"] for m in msgs[MAIN])
    late = {
        "id": first[:-1] + ("A" if first[-1] != "A" else "B"),
        "time": {"created": 1797714999000},
        "type": "synthetic",
        "text": "from swint",
        "metadata": {"swint": "01SWINTMESSAGE"},
    }
    assert late["id"] < offsets[str(O.place() / MAIN)]["after"]
    msgs[MAIN].append(late)
    kept, seen = Kept(), []
    O.sync(O.place() / MAIN, kept, offsets=offsets, seen=seen.append)
    assert [e["payload"].get("text") for e in kept.events()] == ["from swint"] and [O.given(x) for x in seen] == [
        "01SWINTMESSAGE"
    ]
    s.close()


def test_a_long_session_is_read_a_page_at_a_time(state, monkeypatch):
    s = OpenCode(page=3)
    register(state, s.port)
    srv = O.Server.open()
    pages = srv.messages(MAIN)
    first = [next(pages) for _ in range(3)]
    assert s.pages == 1 and len(first) == 3  # one page asked for, and the rest only when it is wanted
    s.stuck = O.cursor_after(first[-1]["id"])  # a server that gives the same cursor again
    # its first page, then once with that cursor, and no more
    assert len(list(srv.messages(MAIN))) == 6 and s.pages == 3
    s.stuck = None
    monkeypatch.setattr(O, "HELD", 7)
    kept = Kept()
    O.sync(O.place() / MAIN, kept)
    assert len(kept.bodies) > 2 and len(kept.events()) == 40  # sent in parts
    s.close()


def test_reasoning_never_goes_and_secrets_are_redacted(state):
    msgs = copy.deepcopy(VECTOR["messages"])
    answer = next(m for m in msgs[MAIN] if m["type"] == "assistant" and m["content"][0]["type"] == "text")
    answer["content"].insert(0, {"type": "reasoning", "text": "HIDDEN-THOUGHT"})
    answer["content"][1]["text"] = "the key is sk-ant-" + "a" * 30
    sessions = copy.deepcopy(VECTOR["sessions"])
    sessions[0]["title"] = "about ghp_" + "b" * 36
    s = OpenCode(sessions, msgs)
    register(state, s.port)
    for capture in ("redacted", "metadata", "full"):
        kept = Kept()
        O.sync(O.place() / MAIN, kept, capture)
        sent = json.dumps(kept.bodies)
        assert "HIDDEN-THOUGHT" not in sent and "b" * 36 not in sent
        assert ("a" * 30 in sent) == (capture == "full")
    s.close()


def test_an_answer_still_being_written(state):
    msgs = copy.deepcopy(VECTOR["messages"])
    last = max(
        (m for m in msgs[MAIN] if m["type"] == "assistant" and m["content"][0]["type"] == "tool"), key=lambda m: m["id"]
    )
    del last["time"]["completed"]
    last["content"][0]["state"] = {"status": "running", "input": {"command": "x"}, "metadata": {}}
    s = OpenCode(messages=msgs)
    register(state, s.port)
    kept, offsets = Kept(), {}
    O.sync(O.place() / MAIN, kept, offsets=offsets)
    mine = [e["kind"] for e in kept.events() if e["payload"].get("call_id", "").endswith(last["content"][0]["id"])]
    before = max(
        (m for m in msgs[MAIN] if (m["time"]["created"], m["id"]) < (last["time"]["created"], last["id"])),
        key=lambda m: (m["time"]["created"], m["id"]),
    )
    # its result and tokens come later
    assert mine == ["tool_call"] and offsets[str(O.place() / MAIN)] == {"after": before["id"]}
    s.close()


def test_unknown_kinds_are_left_out_once(state):
    msgs = copy.deepcopy(VECTOR["messages"])
    msgs[MAIN] += [{"id": "msg_" + "z" * 26, "time": {"created": 1797713399999}, "type": "hologram"}] * 2
    s = OpenCode(messages=msgs)
    register(state, s.port)
    said = []
    O.sync(O.place() / MAIN, Kept(), log=said.append)
    assert sum("hologram" in x for x in said) == 1
    s.close()


def test_a_message_not_as_known_stops_it(state):
    msgs = copy.deepcopy(VECTOR["messages"])
    msgs[MAIN].append({"id": 7, "type": "user"})
    s = OpenCode(messages=msgs)
    register(state, s.port)
    with pytest.raises(O.Unknown, match="does not know"):
        O.sync(O.place() / MAIN, Kept())
    s.close()


def test_listing_and_finding(oc):
    paths = O.sessions()
    assert [O.session_of(p) for p in paths] == [MAIN]  # no subagents in the list
    assert O.title(paths[0]) == "Done after 0 calls." and O.active(paths[0]) > 1.7e9
    assert (
        O.find(MAIN[:12], paths) == paths
        and O.find(MAIN[4:12], paths) == paths
        and O.find(O.short(MAIN), paths) == paths
    )
    assert O.find("done after", paths) == paths and O.find(MAIN[:8], paths) == []


# ---------- messages and stop


@pytest.fixture
def allowed():
    def allow(*ops):
        O.add_hooks(MAIN, set(ops), None)

    yield allow
    O.remove_hooks(None, None)


def test_nothing_is_written_unless_allowed(oc, allowed):
    with pytest.raises(ValueError):
        O.push(MAIN, "c1", "hello")
    with pytest.raises(ValueError):
        O.halt(MAIN)
    allowed("message")
    with pytest.raises(ValueError):
        O.halt(MAIN)
    allowed("stop", "pause")
    with pytest.raises(ValueError):
        O.push(MAIN, "c1", "hello")
    assert oc.posted == [] and O._allowed[MAIN] == {"stop"}  # pause is not something it can be given


@pytest.mark.parametrize("keeps", [True, False])
def test_a_message_from_the_operator_is_a_prompt_of_the_persons(oc, allowed, keeps):
    """OpenCode records it as what the person wrote, since the operator speaks for them. Found by our metadata, or,
    should OpenCode not keep that, by the id that swint chose for it."""
    oc.keeps = keeps
    allowed("message")
    O.push(MAIN, "01JCOMMAND", "look at the tides")
    # again, after a failure: OpenCode adds nothing
    O.push(MAIN, "01JCOMMAND", "look at the tides")
    (p1, b1), (p2, b2) = oc.posted
    assert p1 == p2 == f"/api/session/{MAIN}/prompt" and b1 == b2
    assert b1 == {"id": b1["id"], "text": "look at the tides", "metadata": {"swint": "01JCOMMAND"}, "delivery": "steer"}
    # it sorts by time, as OpenCode's do
    assert O.MESSAGE.fullmatch(b1["id"]) and b1["id"][4:16] > max(m["id"] for m in VECTOR["messages"][MAIN])[4:16]
    seen, kept = [], Kept()
    O.sync(O.place() / MAIN, kept, seen=seen.append)
    ours = [x for x in seen if O.given(x)]
    # "x" is a message of swint that was recorded with the session, from when swint gave them as synthetic messages
    assert [O.given(x) for x in ours] == ["x", "01JCOMMAND"] and not any(O.typed(x) for x in ours)
    assert [x["message"]["text"] for x in seen if O.typed(x)] == ["hello", "TOOLS 4", "TOOLS 20", "SUB"]
    assert all(x["timestamp"].endswith("+00:00") for x in seen) and len(seen) == len(VECTOR["messages"][MAIN]) + 1
    sent = [e["payload"] for e in kept.events() if e["kind"] == "message" and "look at the tides" in str(e["payload"])]
    assert sent == [{"from": "operator", "via": "console", "meta": False, "text": "look at the tides"}]
    assert O.withdraw(MAIN, {"01JCOMMAND"}) == set()
    assert "connect" not in O.TAKES  # so no other agent's message is ever given as a prompt


def test_a_stop_interrupts_each_subagent(oc, allowed):
    allowed("stop")
    oc.busy = {KID}  # the parent waits, its subagent works
    assert O.halt(MAIN) == 1
    assert [p for p, _ in oc.posted] == [f"/api/session/{MAIN}/interrupt", f"/api/session/{KID}/interrupt"]
    assert all(b == {} for _, b in oc.posted)  # never resume=true


def test_lines_that_say_nothing():
    for line in (
        {},
        {"message": None},
        {"message": {"type": "synthetic"}},
        {"message": {"type": "synthetic", "metadata": {"swint": 3}}},
        {"message": {"type": "user", "id": "msg_unknown"}},
        {"message": {"type": "tool", "metadata": {"swint": "x"}}},
    ):
        assert O.given(line) is None and O.rests(line) is None
    assert O.typed({"message": {"type": "user"}}) and not O.typed({"message": {"type": "synthetic"}})
    assert O.given({"message": {"type": "user", "metadata": {"swint": "x"}}}) == "x"
    assert not O.typed({"message": {"type": "user", "metadata": {"swint": "x"}}})


@pytest.fixture
def watching(oc, tmp_path, monkeypatch):
    """`swint watch -t opencode` up to where it would stream: what it was allowed and what it said."""
    pytest.importorskip("cryptography")
    from swint import control
    from test_commands import S
    from test_control import Api

    api, seen = Api(S), {}
    monkeypatch.setattr(offsets, "OFFSETS", tmp_path / "offsets.json")
    monkeypatch.setattr(control, "FOLDER", tmp_path / "control")
    monkeypatch.setattr(control, "SETUP", tmp_path / "control.json")
    monkeypatch.setattr(
        control, "get", lambda path, run=None, after=0: api(path) if run is None else {"commands": [], "next": 0}
    )
    monkeypatch.setattr(
        watch, "transport", lambda: type("T", (), {"url": "https://x", "failed": [], "send": lambda self, b: {}})()
    )
    monkeypatch.setattr(cli.sys, "stdin", type("Tty", (), {"isatty": lambda self: True})())
    monkeypatch.setattr("builtins.input", lambda q: "yes")
    monkeypatch.setattr(watch, "settings", lambda: ("https://x", "key", None))

    def sync(path, *a, **kw):
        seen.update(said=set(kw.get("allows", ())), allowed=set(O._allowed.get(MAIN, ())))
        raise KeyboardInterrupt

    monkeypatch.setattr(O, "sync", sync)
    return seen


@pytest.mark.parametrize(
    "flags,allow",
    [
        ([], set()),
        (["-w"], {"message"}),
        (["-x"], {"stop"}),
        (["-wx"], {"message", "stop"}),
        (["--allow", "stop"], {"stop"}),
    ],
)
def test_watch_flags(watching, capsys, flags, allow):
    cli.main(["-t", "opencode", *(flags or ["-r"]), MAIN, "--foreground"])
    out = capsys.readouterr().out
    assert watching.get("said", set()) == watching.get("allowed", set()) == allow
    # -w and -x say what OpenCode cannot be given
    assert ("can't yet pause" in out) == bool({"-x", "-wx", "-w"} & set(flags))
    assert O._allowed == {}  # what the watch allowed ends with it


@pytest.mark.parametrize("op", ["pause", "resume", "connect"])
def test_what_opencode_cannot_be_given(watching, op):
    with pytest.raises(SystemExit, match="doesn't support this yet"):
        cli.main(["-t", "opencode", "--allow", op, MAIN, "--foreground"])
