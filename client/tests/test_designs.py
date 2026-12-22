"""Launching a whole design: what this machine allows, and that what runs is what was signed."""

import hashlib
import json
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from test_runner import as_, command, config, make, over, place, receipts, told, until, why  # noqa: F401
from test_swarm import spec as whole
from test_tls import MAKE_CERT

from swint import runner_config, swarm
from swint.runner import Setup

ALLOWED = {
    "live": True,
    "max_usd": 0.5,
    "max_minutes": 30,
    "max_agents": 5,
    "connections": {"openrouter": "MODEL_KEY"},
    "models": {"openrouter:lab/small": {"input": 1, "output": 2}},
}


def design(**kw):
    return {**whole(**kw), "runner": {"kind": "none"}}


@pytest.fixture
def lab(make, place):  # noqa: F811
    """A runner that takes designs, and `launch(design)` as swint would pass it on."""

    def lab(allowed=None, templates=None, **kw):
        r, api = make(
            designs={**ALLOWED, "env_file": str(place / "env"), **(allowed or {})},
            folder=f"state{len(list(place.iterdir()))}",
            **kw,
        )
        texts, plain = {}, type(api).__call__

        class Api(type(api)):
            def __call__(self, method, path, body=None, key=None, **params):
                if path.startswith("/v1/runner/designs/"):
                    return {"text": texts[path.rsplit("/", 1)[1]]}
                return plain(self, method, path, body, key, **params)

        api.__class__ = Api

        def launch(d, run="run-1", text=None, **args):
            raw = d if isinstance(d, str) else json.dumps(d)
            sha = hashlib.sha256(raw.encode()).hexdigest()
            texts[sha] = raw if text is None else text
            return command(
                "launch",
                {
                    "runner": "lab",
                    "design_sha256": sha,
                    "name": "Night shift",
                    "mode": "dry-run",
                    "usd": None,
                    "minutes": 5,
                    **args,
                },
                run,
            )

        r.launch_of = launch
        return r, api

    return lab


@pytest.fixture
def swint_server(tmp_path_factory):
    """Over HTTPS with a certificate of its own, as on a private server."""
    tls = tmp_path_factory.mktemp("tls")
    subprocess.run([str(MAKE_CERT), "127.0.0.1", str(tls)], check=True, capture_output=True)
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(
                (self.headers["Authorization"], json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    s = HTTPServer(("127.0.0.1", 0), H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(tls / "server.crt", tls / "server.key")
    s.socket = ctx.wrap_socket(s.socket, server_side=True)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"https://127.0.0.1:{s.server_port}", (tls / "ca.crt").read_text(), got
    s.shutdown()
    s.server_close()


def test_a_design_from_launch_to_done(lab, swint_server):
    """With the real program, as a process of its own."""
    r, api = lab()
    api.url, api.ca, got = swint_server
    r.take(
        r.launch_of(
            design(
                types=[{**whole()["types"][0], "prompt": "Study {{topic}}.", "task": "Begin with {{topic}}."}],
                task="All about {{topic}}.",
                fields={"topic": "tides"},
            )
        )
    )
    assert over(r) == ("finished", None), (r.folder / "runs" / "run-1" / "stderr.log").read_text()
    spec = next(b["spec"] for p, b, _ in api.got if p.endswith("/state") and b["state"] == "accepted")
    assert (spec["task"], spec["types"][0]["task"]) == ("All about tides.", "Begin with tides.")
    assert spec["types"][0]["prompt"] == "Study tides." and (
        spec["id"],
        spec["name"],
        spec["runner"],
        spec["budget"],
    ) == ("run-1", "Night shift", {"kind": "dry-run"}, {"minutes": 5})
    assert (
        {a for a, _ in got} == {"Bearer swint_runkey"}
        and {b["run"]["id"] for _, b in got} == {"run-1"}
        and {b["run"]["mode"] for _, b in got} == {"dry-run"}
    )
    assert (
        sum(e["kind"] == "output" for _, b in got for e in b["events"]) == 6
        and sum(len(b.get("exact_edges", [])) for _, b in got) == 6
    )
    assert r.records["run-1"]["by"] and r.records["run-1"]["sha256"]


def test_words_from_the_operator_in_a_dry_run(lab, swint_server):
    """With the real program: both kinds arrive at the agents, and what is reported carries the signed commands."""
    r, api = lab(allow_inject=True, operator_messages={"seconds_between": 0})
    api.url, api.ca, got = swint_server
    r.take(
        r.launch_of(
            {
                **design(types=[{**whole()["types"][0], "operator": ["message", "inject"]}]),
                "runner": {"kind": "none", "dry_turn_seconds": 1},
            }
        )
    )
    until(r, lambda: r.records["run-1"]["state"] == "running")
    r.take(told({"type": "worker"}))
    r.take(as_("worker-1", "worker-2"))
    assert over(r) == ("finished", None), (r.folder / "runs" / "run-1" / "stderr.log").read_text()
    r.report()
    assert sorted((s, a) for s, a, _ in receipts(api) if a) == [
        ("delivered", "worker-1"),
        ("delivered", "worker-2"),
        ("delivered", "worker-2"),
        ("delivered", "worker-3"),
    ]
    said = [e for _, b in got for e in b["events"] if e["kind"] == "message" and "command" in e["payload"]]
    (edge,) = [e for _, b in got for e in b.get("exact_edges", []) if "command" in e]
    (mine,) = [e for e in said if e["payload"].get("injected")]
    assert (
        len(said) == 4
        and (edge["from"], edge["to"], edge["command"], edge["evidence"])
        == ("worker-1", "worker-2", mine["payload"]["command"], mine["id"])
        and mine["agent_id"] == "worker-2"
    )


def test_only_what_was_signed_runs(lab):
    r, _ = lab()
    good = design()
    assert (
        why(r, r.launch_of(good, text=json.dumps(design(types=[{**good["types"][0], "prompt": "Other."}]))))
        == "the design is not the one that was signed"
    )
    assert (
        why(r, r.launch_of(good, "run-2", text=" " * (runner_config.MAX_DESIGN + 1)))
        == "the design is not the one that was signed"
    )
    r.api.down = True
    r.api.__class__.__call__ = lambda *a, **k: (_ for _ in ()).throw(OSError())
    assert why(r, r.launch_of(good, "run-3")).startswith("swint did not give the design")


def test_what_this_machine_does_not_allow(lab, make):  # noqa: F811
    r, _ = lab()
    t, live = design()["types"][0], {"mode": "live", "usd": 0.5}
    n = iter(range(1, 99))
    no = lambda d, **kw: why(r, r.launch_of(d, f"run-{next(n)}", **kw))
    assert (
        no("[") == "the design is not JSON"
        and no("[" * 100_000) == "the design is not JSON"
        and no("[]") == "the design is not valid: a design must be an object"
    )
    assert no({**design(), "command": ["sh"]}) == "the design is not valid: command is not known"
    assert no(design(types=[{**t, "n": 0}])) == "the design is not valid: types[0].n is out of range"
    assert no(design(types=[{**t, "n": 6}])) == "6 agents, but this machine allows 5"
    big = {**t, "model": {**t["model"], "id": "lab/big"}}
    for mode in ({}, live):
        assert "the model lab/big is not allowed on this machine" in no(design(types=[big]), **mode)
        assert "the model lab/big is not allowed on this machine" in no(
            design(agents={"worker-1": {"model": big["model"]}}), **mode
        )
    for bad in (11, -1, "5", True):
        assert "runner" in no({**design(), "runner": {"kind": "none", "dry_turn_seconds": bad}})
    assert "needs a sandbox" in no(
        design(types=[{**t, "harness": "claude-code"}])
    ) and "sources are not possible yet" == no(design(sources=[{"id": "a", "kind": "github", "ref": {}}]))
    assert "does not define" in no(design(types=[{**t, "prompt": "{{secret}}"}]))
    assert "for the whole swarm is not possible yet" in no(
        design(budget={"tokens": 5})
    ) and "for one agent is not possible yet" in no(design(types=[{**t, "limits": {"minutes": 1}}]))
    assert (
        no(design(), **{**live, "usd": 0.6}) == "more than the $0.5 a run may spend here"
        and no(design(), minutes=31) == "more than the 30 minutes allowed here"
    )
    assert no(design(), template="survey") == "malformed" and no(design(), command=["sh"]) == "malformed"
    assert r.children == {} and r.records.keys() <= {"earlier"}
    dry, _ = lab({"live": False})
    assert why(dry, dry.launch_of(design(), **live)) == "designs may only run dry here"
    off, _ = lab(trust_console_launches=False)
    assert why(off, off.launch_of(design())) == "launches from the console are turned off on this runner"
    none, _ = make(folder="none")
    assert why(none, r.launch_of(design(), "run-x")) == "this runner does not take designs"


def test_a_live_design(lab, place):  # noqa: F811
    """A stand-in for the program, so that nothing is called: what it is given, and that it gets no model key."""
    r, api = lab(templates=[])
    (place / "env").write_text("MODEL_KEY=abc\nOTHER_SECRET=def\n")
    r.s.designs.command = [str(place / "work" / "run.py")]
    (place / "work" / "run.py").write_text(
        (place / "work" / "run.py").read_text().replace('start["spec"]["fields"]["do"]', '"spend"')
    )
    r.take(r.launch_of(design(), mode="live", usd=0.5))
    assert over(r) == ("finished", None) and r.committed() == 0  # it says 0.2, but made no call
    got = json.loads((r.folder / "runs" / "run-1" / "got.json").read_text())
    assert (
        "MODEL_KEY" not in got["env"]
        and got["env"]["SWINT_GATEWAY_URL"].startswith("http://127.0.0.1:")
        and len(got["env"]["SWINT_GATEWAY_TOKEN"]) > 30
        and "OTHER_SECRET" not in got["env"]
        and "SECRET_OF_THE_RUNNER" not in got["env"]
    )
    assert got["start"]["design"] == {"connections": {"openrouter": "openrouter"}, "models": ALLOWED["models"]} and got[
        "start"
    ]["spec"]["runner"] == {"kind": "one-process", "models": "live"}
    told = json.dumps([b for _, b, _ in api.got] + [r.s.public()])
    assert "MODEL_KEY" not in told and "abc" not in told.replace("abcdef", "") and str(place / "env") not in told


def test_a_config_for_designs(place):  # noqa: F811
    ok = {**ALLOWED, "env_file": str(place / "env")}
    s = Setup({**config(place, designs=ok), "templates": []})
    assert s.public()["designs"]["models"] == ALLOWED["models"] and s.public()["designs"]["connections"] == [
        "openrouter"
    ]
    assert not any("dry run here" in x for x in s.live_notes({})) and any(
        "limit at the model provider" in x for x in s.live_notes({})
    )
    assert any(
        "no key for openrouter, which designs may call" in x
        for x in Setup(config(place, designs={**ok, "connections": {"openrouter": "NOT_THERE"}})).live_notes({})
    )
    long = {"openrouter:lab/small": {**ALLOWED["models"]["openrouter:lab/small"], "max_output": 64000}}
    s = Setup({**config(place, designs={**ok, "models": long}), "templates": []})
    assert (
        s.designs.start()["models"] == long
        and s.public()["designs"]["models"] == long
        and not any("max_output" in x for x in s.live_notes({}))
    )
    assert any("no max_output for openrouter:lab/small:" in x for x in Setup(config(place, designs=ok)).live_notes({}))
    for bad in (
        {"models": {"openrouter:x": {"input": 1, "output": 1, "max_output": 0}}},
        {"models": {"openrouter:x": {"input": 1, "output": 1, "max_output": "9"}}},
        {"live": 1},
        {"max_agents": True},
        {"max_agents": 501},
        {"max_usd": 0},
        {"models": {}},
        {"models": {"mistral:x": {"input": 1, "output": 1}}},
        {"models": {"openrouter:x": {"input": 1}}},
        {"models": {"openrouter:x": {"input": 0, "output": 1}}},
        {"connections": {"openrouter": "sk-or-v1"}},
        {"connections": {"x": {"provider": "mistral", "key": "A"}}},
        {"connections": {"x": {"provider": "anthropic"}}},
        {"connections": {"x": {"provider": "anthropic", "key": "a-b"}}},
        {"connections": {"x": 5}},
        {"env_file": "env"},
        {"harnesses": ["claude-code"]},
        {"command": ["sh"]},
    ):
        with pytest.raises(ValueError):
            Setup(config(place, designs={**ok, **bad}))
    (place / "env").write_text("ANTHROPIC_API_KEY=x1\nMINE=x2\n")
    both = {**ok["models"], "anthropic:claude-x": {"input": 4, "output": 20}}
    for given, names in (
        (None, {"anthropic": "anthropic"}),
        (
            {"openrouter": "MINE", "anthropic": "ANTHROPIC_API_KEY"},
            {"openrouter": "openrouter", "anthropic": "anthropic"},
        ),
        (
            {
                "lab": "MINE",
                "work": {"provider": "anthropic", "key": "MINE"},
                "gone": {"provider": "anthropic", "key": "NOT_THERE"},
            },
            {"lab": "openrouter", "work": "anthropic"},
        ),
    ):
        s = Setup(
            {
                **config(
                    place,
                    designs={
                        **{k: v for k, v in ok.items() if k != "connections"},
                        "models": both,
                        **({"connections": given} if given else {}),
                    },
                ),
                "templates": [],
            }
        )
        assert (
            s.public()["designs"]["providers"] == names
            and s.public()["providers"] == sorted(set(names.values()))
            and s.designs.keys().keys() == names.keys()
        )
        assert "MINE" not in json.dumps(s.public()) and "x1" not in json.dumps(s.public())
    (place / "env").chmod(0o644)
    with pytest.raises(ValueError, match="can be read by other users"):
        Setup(config(place, designs=ok))


def test_a_live_run_is_rehearsed(monkeypatch):
    from test_swarm import Provider, play

    p = Provider()
    real, seen = swarm.Swarm.go, []

    def go(self):
        seen.append((type(self.call).__name__, self.spec["schedule"].get("rounds"), len(p.seen)))
        if isinstance(self.call, swarm.Scripted) and fail:
            raise RuntimeError("no")
        return real(self)

    monkeypatch.setattr(swarm.Swarm, "go", go)
    fail, s = False, whole(schedule={"mode": "rounds", "rounds": 5, "order": "together"})
    _, said, ev = play(s, p)
    # nothing of the rehearsal is reported
    assert (
        seen == [("Scripted", 3, 0), ("Live", 5, 0)]
        and said[-1] == {"type": "done"}
        and len(p.seen) == 15
        and len(ev.of("output")) == 15
    )
    fail = True
    _, said, ev = play(s, p)
    assert said == [{"type": "refused", "why": "its rehearsal with scripted agents failed: no"}] and len(p.seen) == 15
