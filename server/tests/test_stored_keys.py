"""Stored keys from the console's command to a live run: the real API, the real key service and the real runner. Only
the provider is a stand-in."""

import base64
import hashlib
import io
import json
import socket
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from swint_server import db
from test_commands import H, ulid
from test_runners import DESIGNS, about, env, launch_design, record  # noqa: F401

ROOT = Path(__file__).parents[2]
KEY = "sk-or-v1-" + "a" * 40 + "WXYZ"
TOKEN = "t" * 40


@pytest.fixture
def provider(monkeypatch):
    """Where a key is tested, and models are called."""
    monkeypatch.syspath_prepend(str(ROOT / "client"))
    from swint import gateway

    seen = []

    class H_(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, d, status=200):
            b = json.dumps(d).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            seen.append((self.path, self.headers["Authorization"]))
            ok = self.headers["Authorization"] == f"Bearer {KEY}"
            self.reply(
                {"data": {"limit": 25, "limit_remaining": 20, "limit_reset": "monthly", "usage": 5}} if ok else {},
                200 if ok else 401,
            )

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers["Authorization"]))
            self.reply(
                {
                    "choices": [{"message": {"role": "assistant", "content": "A result."}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.01},
                }
            )

    s = ThreadingHTTPServer(("127.0.0.1", 0), H_)
    threading.Thread(target=s.serve_forever, args=(0.05,), daemon=True).start()
    monkeypatch.setitem(gateway.PROVIDERS, "openrouter", f"http://127.0.0.1:{s.server_port}")
    yield seen
    s.shutdown()
    s.server_close()


@pytest.fixture
def service(env, provider, monkeypatch, tmp_path):  # noqa: F811
    """The key service on a port of its own. Stops and starts again with `on` and `off`."""
    import uvicorn

    monkeypatch.syspath_prepend(str(ROOT / "keyservice"))
    from swint.commands import pin_of
    from swint_keys import __main__ as cli
    from swint_keys.app import app as keys_app
    from swint_server.commands import parse_key

    _, _, b = env
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    folder = tmp_path / "volume"
    folder.mkdir()
    e = {
        "SWINT_KEYS_SECRET_A": "11" * 32,
        "SWINT_KEYS_TOKEN": TOKEN,
        "SWINT_KEYS_PINS": pin_of(parse_key(b["sign"].text)[1]),
        "SWINT_KEYS_PEOPLE": "op@example.com",
        "SWINT_KEYS_FOLDER": str(folder),
    }
    monkeypatch.setenv("SWINT_KEYS_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("SWINT_KEYS_TOKEN", TOKEN)
    lines = []
    server = uvicorn.Server(
        uvicorn.Config(keys_app(e, log=lines.append), host="127.0.0.1", port=port, log_level="error")
    )
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    end = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < end
        time.sleep(0.01)

    def off():
        server.should_exit = True
        t.join(10)

    yield {"lines": lines, "cli": lambda *a: cli.main(list(a), e, lines.append), "off": off}
    off()


N = iter(range(5 * 10**6, 6 * 10**6))


def change(c, a, do, id, public=None, key=KEY, **args):
    from swint import sealed

    more = {}
    if do in ("add", "replace"):
        blob = sealed.seal(
            sealed.parse(public, sealed.SERVICE), sealed.for_service(a["pid"], id, "openrouter"), key.encode()
        )
        args["sealed_sha256"], more = hashlib.sha256(blob).hexdigest(), {"sealed": base64.b64encode(blob).decode()}
    now = int(time.time() * 1000)
    return c.post(
        "/v1/stored-keys",
        json={
            "command": a["sign"](
                a["pid"],
                id=ulid(next(N)),
                run="keys",
                op="stored-key",
                args={"do": do, "id": id, **args},
                issued=now,
                expires=now + 60_000,
            ),
            **more,
        },
        headers=H(a["control"]),
    )


def test_without_a_key_service(env, monkeypatch):  # noqa: F811
    c, a, _ = env
    monkeypatch.delenv("SWINT_KEYS_URL", raising=False)
    assert c.get("/v1/stored-keys", headers=H(a["read"])).json() == {
        "on": False,
        "keys": [],
        "runners": [],
        "providers": [],
    }
    now = int(time.time() * 1000)
    e = a["sign"](
        a["pid"],
        id=ulid(next(N)),
        run="keys",
        op="stored-key",
        args={"do": "remove", "id": ulid(1)},
        issued=now,
        expires=now + 60_000,
    )
    r = c.post("/v1/stored-keys", json={"command": e}, headers=H(a["control"]))
    assert (r.status_code, r.json()["detail"]) == (409, "this swint stores no keys") and c.post(
        "/v1/commands", json=e, headers=H(a["control"])
    ).status_code == 422
    for who in ("read", "runner", "ingest", "listen"):
        assert c.post("/v1/stored-keys", json={"command": e}, headers=H(a[who])).status_code == 403
    assert c.get("/v1/stored-keys", headers=H(a["ingest"])).status_code == 403
    from swint_server import stored

    monkeypatch.setenv("SWINT_KEYS_TOKEN", TOKEN)
    monkeypatch.setenv("SWINT_KEYS_URL", "http://keys.example.com")
    with pytest.raises(RuntimeError):
        stored.service()
    monkeypatch.setenv("SWINT_KEYS_URL", "http://swint-keys.railway.internal:8080")
    assert stored.service()[0].endswith(":8080")


def test_a_stored_key_from_the_console_to_a_live_run(env, service, provider, tmp_path):  # noqa: F811
    from swint import runner, sealed
    from swint.commands import pin_of
    from swint_server.commands import parse_key

    c, _, b = env
    (tmp_path / "state").mkdir(mode=0o700)
    (tmp_path / "keys.env").write_text("")
    (tmp_path / "keys.env").chmod(0o600)
    tmp_path.chmod(0o700)
    setup = runner.Setup(
        {
            "name": "lab",
            "project": b["pid"],
            "pins": [pin_of(parse_key(b["sign"].text)[1])],
            "trust_console_launches": True,
            "max_running": 2,
            "max_usd_per_day": 5,
            "stored_keys": ["openrouter"],
            "designs": {
                "live": True,
                "max_usd": 1,
                "max_minutes": 60,
                "max_agents": 5,
                "env_file": str(tmp_path / "keys.env"),
                "models": DESIGNS["models"],
            },
        }
    )

    class Api:
        url, ca = "https://127.0.0.1:1", None

        def __call__(self, method, path, body=None, key=None, **params):
            r = c.request(method, path, json=body, params=params, headers=H(key or b["runner"]))
            if r.status_code >= 400:
                raise urllib.error.HTTPError(path, r.status_code, r.text, {}, io.BytesIO(r.content))
            return r.json()

    r = runner.Runner(setup, Api(), tmp_path / "state", lambda m: None)
    r.announce()
    shown = next(x for x in c.get("/v1/runners", headers=H(b["read"])).json()["runners"] if x["name"] == "lab")
    mine = sealed.sha(sealed.public_of(r.seal))
    assert (
        shown["stored_keys"] == ["openrouter"]
        and shown["seal_key"] == mine
        and shown["stored_connections"] == {"openrouter": "openrouter"}
    )
    listed = lambda: c.get("/v1/stored-keys", headers=H(b["read"])).json()  # noqa: E731
    public, id = listed()["public"], ulid(next(N))
    d = {
        "spec": "swint.swarm/1",
        "id": "x",
        "name": "x",
        "types": [
            {
                "id": "worker",
                "n": 2,
                "model": {"provider": "openrouter", "id": "lab/small", "connection": "openrouter"},
                "harness": "messages-loop",
                "prompt": "Work.",
            }
        ],
        "topology": {"preset": "all"},
        "schedule": {"mode": "rounds", "rounds": 1, "order": "together"},
        "gate": {"mode": "observe"},
        "runner": {"kind": "none"},
    }
    sha = c.post("/v1/designs", json={"text": json.dumps(d)}, headers=H(b["control"])).json()["sha256"]

    def run(name, *want):
        assert launch_design(c, b, name, sha, mode="live", usd=0.5).status_code == 200
        end = time.monotonic() + 30
        while record(c, b, name)["state"] not in want:
            assert time.monotonic() < end, record(c, b, name)
            r.tick()
            r.guard()
            time.sleep(0.02)
        r.report()
        return record(c, b, name)

    try:
        assert "no stored key of" not in run("no-key-yet", "refused")["why"]
        bad = change(
            c,
            b,
            "add",
            id,
            public,
            key="sk-or-v1-" + "c" * 40,
            provider="openrouter",
            label="Lab",
            runners=["lab"],
            usd=2,
        )
        assert (bad.status_code, bad.json()["detail"]) == (
            409,
            "openrouter doesn't accept this key. Nothing was saved",
        )
        assert (
            change(c, b, "add", id, public, provider="openrouter", label="Lab", runners=["lab"], usd=2).status_code
            == 200
        )
        assert "lab is not enrolled" in run("not-enrolled", "refused")["why"]
        service["cli"]("enroll", b["pid"], "lab", mine)
        x = run("with-key", "finished")
        calls = [a for p, a in provider if p == "/chat/completions"]
        assert (
            len(calls) >= 2
            and set(calls) == {f"Bearer {KEY}"}
            and x["spent"] == pytest.approx(0.01 * len(calls))
            and x["measured"]
        )
        (k,) = listed()["keys"]
        assert (k["id"], k["tail"], k["runners"], k["usd"], k["about"]["limit"]) == (id, "WXYZ", ["lab"], 2, 25) and k[
            "spent"
        ] == pytest.approx(x["spent"])
        # once for a run, only while it starts, only for its own runner
        assert (
            c.post(
                "/v1/runner/runs/with-key/stored-key", json={"provider": "openrouter"}, headers=H(b["runner"])
            ).status_code
            == 409
        )
        assert (
            c.post(
                "/v1/runner/runs/with-key/stored-key", json={"provider": "openrouter"}, headers=H(b["read"])
            ).status_code
            == 403
        )
        assert (
            c.post(
                "/v1/runner/runs/nothing/stored-key", json={"provider": "openrouter"}, headers=H(b["runner"])
            ).status_code
            == 404
        )
        assert change(c, b, "rules", id, runners=["lab"], usd=0.03).status_code == 200
        x = run("a-little", "finished", "stopped")  # 0.01 is left for it, so it may not get far
        assert (
            x["spent"] <= 0.02 and r.records["a-little"]["usd"] == pytest.approx(0.01) and "swint" not in str(x["why"])
        )
        assert change(c, b, "remove", id).status_code == 200 and listed()["keys"] == []
        assert "no stored key of openrouter is for lab" in run("removed", "refused")["why"]
        service["off"]()
        assert (
            "HTTP 502" in run("service-down", "refused")["why"]
            and c.get("/v1/stored-keys", headers=H(b["read"])).status_code == 502
        )
    finally:
        for child in r.children.values():
            child.p.kill()
        r.held.close()
    with db.owner_conn() as o:
        log = o.execute(
            "select actor, op, target, detail from audit where project_id = %s and op like 'stored-key:%%' order by at",
            (b["pid"],),
        ).fetchall()
        everything = "".join(
            json.dumps(
                [dict(x) for x in o.execute(f"select to_jsonb(t) as t from {t} t where project_id = %s", (b["pid"],))],
                default=str,
            )
            for t in ("audit", "commands", "runners", "launches", "events", "gateway_calls", "runs")
        )
    assert [(x["actor"], x["op"]) for x in log] == [
        ("op@example.com", "stored-key:add"),
        ("runner:lab", "stored-key:deliver"),
        ("op@example.com", "stored-key:rules"),
        ("runner:lab", "stored-key:deliver"),
        ("op@example.com", "stored-key:remove"),
    ]
    assert log[1]["target"] == {"key": id} and log[1]["detail"]["run"] == "with-key"
    files = "".join(f.read_text(errors="replace") for f in (tmp_path / "state").rglob("*") if f.is_file())
    assert all(KEY not in x and KEY[:-4] not in x for x in (everything, files, json.dumps(service["lines"])))


def test_the_api_starts_with_what_it_needs_to_reach_the_key_service():
    from swint_server.bootstrap import unprivileged

    kept = {"SWINT_APP_DSN": "a", "SWINT_KEYS_URL": "u", "SWINT_KEYS_TOKEN": "t", "PORT": "1"}
    gone = {
        "SWINT_OWNER_DSN": "o",
        "SWINT_OWNER_PASSWORD": "p",
        "SWINT_KEYS_SECRET_A": "s",
        "PGPASSWORD": "p",
        "DATABASE_URL": "d",
    }
    assert unprivileged({**kept, **gone}) == kept
