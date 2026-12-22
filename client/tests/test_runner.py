"""The runner against a scripted program that calls no model, and a stand-in for swint."""

import hashlib
import io
import json
import os
import sys
import threading
import time
import urllib.error

import pytest

from swint import cli, client, gateway, runner, runner_child, runner_config, template
from swint.commands import Rejected, pin_of, shown
from swint.runner import Runner, Setup

from test_commands import S, Signer, b64

PROGRAM = (
    f"#!{sys.executable}"
    + r"""
import json, os, signal, subprocess, sys, time

out = lambda o: print(json.dumps(o), flush=True)
line = sys.stdin.readline()
start = json.loads(line)
do = start["spec"]["fields"]["do"]
json.dump({"start": start, "env": dict(os.environ)}, open("got.json", "w"))
print("a note for the log", file=sys.stderr)
ID = "01JFABCDEFGHJKMNPQRSTVWXYZ"
wait = lambda: time.sleep(60)
if do == "refuse":
    out({"type": "refused", "why": "too many"})
    sys.exit(0)
if do == "silent":
    wait()
if do == "early done":
    out({"type": "done"})
    wait()
if do == "early spend":
    out({"type": "spend", "usd": 0.1})
    wait()
if do in ("talk", "lie"):
    out({"type": "ready", "takes": ["message", "inject", "dance"]})
    for line in sys.stdin:
        m = json.loads(line)
        if m["type"] == "stop":
            sys.exit(0)
        open("heard", "a").write(line)
        for a in m["to"][:1] if do == "talk" else ["researcher-9"]:
            out({"type": "delivered", "command": m["command"], "agent": a})
out({"type": "ready"})
if do == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    out({"type": "spend", "usd": 0.3})
    out({"type": "spend", "usd": 0.3, "estimate": True})
    wait()
if do.startswith("calls"):
    import urllib.request, urllib.error

    def ask(**kw):
        try:
            r = urllib.request.urlopen(
                urllib.request.Request(
                    os.environ["SWINT_GATEWAY_URL"] + "/openrouter/v1/chat/completions",
                    json.dumps(
                        {
                            "model": "lab/small",
                            "max_tokens": 10,
                            "messages": [{"role": "user", "content": "hi"}],
                            **kw,
                        }
                    ).encode(),
                    {"Authorization": "Bearer " + os.environ["SWINT_GATEWAY_TOKEN"], "X-Swint-Agent": "researcher-1"},
                )
            )
            return json.load(r)["usage"]["cost"]
        except urllib.error.HTTPError as e:
            return e.code

    told = [ask() for _ in range(20 if do == "calls all" else 1)]
    json.dump(told, open("told.json", "w"))
    if do == "calls lie":
        out({"type": "spend", "usd": 0.4})
    if do == "calls all":
        wait()
if do == "spend":
    out({"type": "spend", "usd": 0.2})
if do == "garbage":
    print("hello", flush=True)
    wait()
if do == "list":
    out([1])
    wait()
if do == "long":
    print("x" * 70000, flush=True)
    wait()
if do == "nan":
    out({"type": "spend", "usd": float("nan")})
    wait()
if do == "negative":
    out({"type": "spend", "usd": -1})
    wait()
if do == "cut":
    out({"type": "alert", "id": ID, "agent": "a", "summary": "s", "actions": ["cut"]})
    wait()
if do == "twice":
    out({"type": "ready"})
    wait()
if do == "crash":
    sys.exit(3)
if do == "leaves":
    p = subprocess.Popen(
        ["sleep", "60"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    open("left", "w").write(str(p.pid))
if do == "wait":
    for line in sys.stdin:
        if json.loads(line)["type"] == "stop":
            open("stopped", "w").write(line)
            sys.exit(0)
if do == "alert":
    out(
        {"type": "alert", "id": ID, "agent": "researcher-1", "summary": "Copies <b>", "actions": ["allow", "message"]}
    )
    open("decision", "w").write(sys.stdin.readline())
out({"type": "done"})
"""
)
ALERT = "01JFABCDEFGHJKMNPQRSTVWXYZ"
SHOWN = shown(ALERT, "researcher-1", "Copies <b>", ["allow", "message"])
TEMPLATE = {
    "template": "swint.template/1",
    "id": "survey",
    "version": "1.0.0",
    "name": "Survey",
    "fields": {
        "type": "object",
        "additionalProperties": False,
        "required": ["do"],
        "properties": {
            "do": {"type": "string", "maxLength": 20},
            "topic": {"type": "string", "maxLength": 100, "default": "tides"},
        },
    },
    "swarm": {"runner": {"kind": "none"}, "types": [{"id": "researcher", "n": 3, "prompt": "Study {{topic}}."}]},
}

EARLIER = {
    "run": "earlier",
    "mode": "dry-run",
    "state": "finished",
    "told": "finished",
    "sha256": hashlib.sha256(json.dumps(TEMPLATE).encode()).hexdigest(),
    "usd": 0,
    "spent": 0,
    "estimated": False,
    "why": None,
    "started": 0,
}


class Swint:
    """Keeps what the runner sends."""

    url, ca = "https://swint.test", None

    def __init__(self):
        self.got, self.waiting, self.down = [], [], False

    def __call__(self, method, path, body=None, key=None, **params):
        if self.down:
            raise OSError("no network")
        if path == "/v1/control-keys":
            return {"keys": [{"public": S.text}, {"public": Signer(b"\x05" * 32).text}]}
        if path == "/v1/runner/commands":
            new, self.waiting = self.waiting, []
            return {"commands": new, "next": params["after"] + len(new)}
        self.got.append((path, body, key))
        return {"key": "swint_runkey"} if path.endswith("/key") else {"ok": True}

    def states(self, run="run-1"):
        return [b["state"] for p, b, _ in self.got if p == f"/v1/runner/runs/{run}/state"]


@pytest.fixture
def place(tmp_path):
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    (work / "run.py").write_text(PROGRAM)
    (work / "t.json").write_text(json.dumps(TEMPLATE))
    env = tmp_path / "env"
    env.write_text("# keys\nexport MODEL_KEY='abc def'\n")
    env.chmod(0o600)
    (work / "run.py").chmod(0o700)  # run by itself, so that nothing here depends on where this Python is
    (work / "t.json").chmod(0o644)
    return tmp_path


def config(place, listed=None, **kw):
    t = {
        "file": str(place / "work" / "t.json"),
        "command": [str(place / "work" / "run.py")],
        "cwd": str(place / "work"),
        "env_file": str(place / "env"),
        "live": True,
        "max_usd": 0.5,
        "max_minutes": 30,
        "change": {"types.researcher.n": {"min": 2, "max": 8}},
        **(listed or {}),
    }
    return {
        "name": "lab",
        "project": "p1",
        "pins": [pin_of(S.public)],
        "trust_console_launches": True,
        "max_running": 2,
        "max_usd_per_day": 1.0,
        "templates": [t],
        **kw,
    }


@pytest.fixture
def make(place, monkeypatch):
    made = []
    monkeypatch.setenv("SECRET_OF_THE_RUNNER", "x")

    def make(listed=None, folder="state", dry=True, **kw):
        api, said = Swint(), []
        if dry:  # as if a dry run had been done before, so that live ones may start
            (place / folder / "runs" / "earlier").mkdir(parents=True, exist_ok=True)
            (place / folder / "runs" / "earlier" / "record.json").write_text(json.dumps(EARLIER))
        r = Runner(Setup(config(place, listed, **kw)), api, place / folder, said.append)
        r.keys, r.said = {S.id: S.public}, said
        made.append(r)
        return r, api

    yield make
    for r in made:
        for c in r.children.values():
            runner_child._signal_all(c.r["mark"], 9, c.p.pid)
        r.held.close()


N = iter(range(1, 10**6))


def command(op, args, run="run-1", signer=S, **kw):
    now = int(time.time() * 1000)
    return signer(next(N), run=run, op=op, args=args, **{"issued": now, "expires": now + 60_000, **kw})


def launch(do="done", run="run-1", fields=None, signer=S, when=None, **kw):
    sha = hashlib.sha256(json.dumps(TEMPLATE).encode()).hexdigest()
    return command(
        "launch",
        {
            "runner": "lab",
            "template": "survey",
            "template_sha256": sha,
            "name": "Night shift",
            "fields": {"do": do, **(fields or {})},
            "change": {},
            "mode": "dry-run",
            "usd": None,
            "minutes": 5,
            **kw,
        },
        run,
        signer,
        **(when or {}),
    )


def until(r, ok, seconds=20):
    end = time.monotonic() + seconds
    while not ok():
        assert time.monotonic() < end, (r.records, r.said)
        r.guard()
        time.sleep(0.01)


def over(r, run="run-1"):
    until(r, lambda: run not in r.children)
    return r.records[run]["state"], r.records[run]["why"]


def why(r, envelope):
    with pytest.raises(Rejected) as e:
        r.take(envelope)
    return e.value.reason


def test_a_run_from_launch_to_done(make, place):
    r, api = make()
    r.take(launch("alert", fields={"topic": "{{do}} $(id)"}, change={"types.researcher.n": 5}))
    until(r, lambda: r.children["run-1"].alerts)
    r.report()
    for bad, reason in (
        ({"shown": "b" * 64}, "what was shown is not what the program reported"),
        ({"action": "stop"}, "that action was not offered"),
        ({"agent": "researcher-2"}, "the alert is about another agent"),
        ({"alert": ALERT[:-1] + "0"}, "no such alert"),
    ):
        assert (
            why(
                r,
                command(
                    "decide",
                    {"alert": ALERT, "action": "allow", "agent": "researcher-1", "text": None, "shown": SHOWN, **bad},
                ),
            )
            == reason
        )
    decide = command(
        "decide",
        {"alert": ALERT, "action": "message", "agent": "researcher-1", "text": "look again", "shown": SHOWN},
        reason="why not",
    )
    r.take(decide)
    assert why(r, decide) == "already used"
    assert over(r) == ("finished", None)
    r.report()
    assert api.states() == ["accepted", "running", "finished"]
    line = json.loads((place / "work" / "decision").read_text())
    assert (line["type"], line["action"], line["text"], line["by"], line["reason"]) == (
        "decision",
        "message",
        "look again",
        "op",
        "why not",
    )
    receipts = [(b["events"][0]["payload"]["status"], k) for p, b, k in api.got if p == "/v1/ingest"]
    assert receipts == [("rejected", "swint_runkey")] * 4 + [("delivered", "swint_runkey")]
    got = json.loads((place / "work" / "got.json").read_text())
    start, env = got["start"], got["env"]
    assert start["spec"]["types"][0] == {"id": "researcher", "n": 5, "prompt": "Study {{do}} $(id)."} and start["spec"][
        "runner"
    ] == {"kind": "dry-run"}
    assert (
        start["limits"] == {"minutes": 5}
        and start["swint"] == {"url": api.url, "key": "swint_runkey"}
        and start["protocol"] == 1
    )
    assert env["MODEL_KEY"] == "abc def" and "SECRET_OF_THE_RUNNER" not in env
    folder = place / "state" / "runs" / "run-1"
    assert (folder / "stderr.log").read_text() == "a note for the log\n" and all(
        f.stat().st_mode & 0o077 == 0 for f in folder.iterdir()
    )
    assert "swint_runkey" not in (folder / "record.json").read_text()


def test_launches_it_must_refuse(make, place):
    r, api = make()
    live = {"mode": "live", "usd": 0.5}
    for kw, reason in (
        ({"template": "other"}, "the template is not listed here"),
        ({"template_sha256": "0" * 64}, "the template is not the one that was shown"),
        ({"minutes": 31}, "more than the 30 minutes allowed here"),
        ({**live, "usd": 0.51}, "more than the $0.5 a run may spend here"),
        ({"change": {"types.researcher.n": 9}}, "types.researcher.n must be a whole number from 2 to 8"),
        ({"change": {"types.researcher.n": 2.5}}, "types.researcher.n must be a whole number from 2 to 8"),
        ({"change": {"types.researcher.prompt": "x"}}, "types.researcher.prompt cannot be changed here"),
        ({"fields": {"command": "x"}}, "the template has no field 'command'"),
        ({"usd": 1}, "malformed"),
        ({"mode": "live"}, "malformed"),
        ({"command": ["sh"]}, "malformed"),
        ({"runner": "other"}, "not for this runner"),
    ):
        assert why(r, launch(**kw)) == reason
    for run in ("..", "a/b", "*", ".hidden", "x" * 65):
        assert why(r, launch(run=run)) == "malformed"
    past = int(time.time() * 1000) - 1
    assert why(r, launch(when={"expires": past, "issued": past - 5})) == "expired"
    assert why(r, launch(when={"project": "p2"})) == "not for this runner"
    now = int(time.time() * 1000)
    assert (
        why(r, launch(when={"issued": now - 1000, "expires": now - 1000 + 7 * 24 * 3600 * 1000 + 1}))
        == "lasts more than 7 days"
    )
    with pytest.raises(Rejected):
        r.take(launch(signer=Signer(b"\x05" * 32)))  # swint offers that key, but nobody here pinned it
    assert (
        list(r.records) == ["earlier"]
        and not (place / "work" / "got.json").exists()
        and [x.name for x in (place / "state" / "runs").iterdir()] == ["earlier"]
    )
    r.report()
    assert set(api.states()) == {"refused"}
    off, _ = make(folder="off", trust_console_launches=False)
    assert why(off, launch()) == "launches from the console are turned off on this runner"
    dry, _ = make({"live": False}, folder="dry")
    assert why(dry, launch(**live)) == "this template may only run dry here"
    (place / "work" / "t.json").write_text(json.dumps({**TEMPLATE, "name": "Other"}))
    assert why(r, launch()) == "the template is not the one that was shown"


def test_money_of_the_day_and_runs_at_a_time(make):
    r, _ = make(max_running=2)
    live = {"mode": "live", "usd": 0.5}
    r.take(launch("spend", **live))
    assert over(r) == ("finished", None) and r.committed() == pytest.approx(0.2)
    r.take(launch("crash", "run-2", **live))
    # in full, as nobody knows
    assert over(r, "run-2") == (
        "failed",
        "the program ended with code 3 before it was done",
    ) and r.committed() == pytest.approx(0.7)
    assert why(r, launch(run="run-3", **live)) == "more than the $1.0 a day allowed here"
    r.records["run-2"]["started"] -= 25 * 3600
    r.take(launch("done", "run-3", **live))  # finished, but without a word about money
    assert over(r, "run-3") == ("finished", None) and r.committed() == pytest.approx(0.7)
    assert any("run-3: it never reported any spending" in x for x in r.said) and not any(
        "run-1: it never" in x for x in r.said
    )
    for run in ("run-4", "run-5"):
        r.take(launch("wait", run))
    assert why(r, launch(run="run-6")) == "the runner is busy"
    assert why(r, launch(run="run-1")) == "that run id was used before"


def test_the_cap_holds_against_a_program_that_will_not_stop(make, monkeypatch):
    monkeypatch.setattr(runner_child, "GRACE", 0.2)
    monkeypatch.setattr(runner_child, "KILL", 0.3)
    r, api = make()
    r.take(launch("stubborn", mode="live", usd=0.5))
    assert over(r) == ("stopped", "reached its spend cap")
    r.report()
    assert api.got[-1][1] == {"state": "stopped", "why": "reached its spend cap", "spent": 0.6, "estimated": True}


@pytest.mark.parametrize(
    "do, state, reason",
    [
        ("refuse", "refused", "too many"),
        ("early done", "failed", "done before it was ready"),
        ("early spend", "failed", "spending before it was ready"),
        ("spend", "failed", "spending in a dry run"),
        ("garbage", "failed", "not JSON"),
        ("list", "failed", "not an object"),
        ("long", "failed", "too long"),
        ("nan", "failed", "usable amount"),
        ("negative", "failed", "usable amount"),
        ("cut", "failed", "usable actions"),
        ("twice", "failed", "ready twice"),
        ("crash", "failed", "code 3"),
    ],
)
def test_programs_that_do_not_keep_to_it(make, do, state, reason):
    r, _ = make()
    r.take(launch(do))
    got = over(r)
    assert got[0] == state and reason in got[1]


def test_limits_of_time(make, monkeypatch, place):
    r, api = make(max_running=9)
    r.take(launch("wait", "time", minutes=0.005))
    assert over(r, "time") == ("stopped", "reached its time limit") and json.loads(
        (place / "work" / "stopped").read_text()
    ) == {"type": "stop", "why": "time"}
    r.take(launch("wait", "asked"))
    until(r, lambda: r.records["asked"]["state"] == "running")
    r.take(command("stop", {}, "asked"))
    assert (
        over(r, "asked") == ("stopped", "by the operator")
        and why(r, command("stop", {}, "asked")) == "the run is not running"
    )
    r.take(launch("wait", "lost", mode="live", usd=0.1))
    until(r, lambda: r.records["lost"]["state"] == "running")
    r.heard -= runner.LOST + 1
    assert over(r, "lost") == ("stopped", "lost contact with swint")
    monkeypatch.setattr(runner_child, "READY", 0.2)
    r.take(launch("silent", "silent"))
    assert over(r, "silent") == ("failed", "the program was not ready within a minute")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs /proc")
def test_nothing_is_left_behind(make, place):
    r, _ = make()
    r.take(launch("leaves"))
    assert over(r) == ("finished", None)
    pid = int((place / "work" / "left").read_text())

    def gone():
        try:
            return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] == "Z"
        except FileNotFoundError:
            return True

    until(r, gone)


def test_a_runner_that_died(make, place):
    r, _ = make()
    e = launch("wait")
    r.take(e)
    child = r.children["run-1"]
    with pytest.raises(ValueError, match="already running"):
        make()
    r.held.close()  # as if it had been killed
    r.children = {}
    again, api = make()
    assert again.records["run-1"]["state"] == "failed" and why(again, e) == "already used"
    child.p.wait(10)  # the program it left was ended
    again.report()
    assert api.states() == ["failed"]


def test_serving(make, place):
    r, api = make()
    end = threading.Event()
    t = threading.Thread(target=r.serve, args=(end,))
    real, r.talk = r.talk, lambda e: real(e, every=0.05)
    api.down = True
    t.start()
    try:
        deadline = time.monotonic() + 20

        def wait(ok):
            while not ok():
                assert time.monotonic() < deadline, (api.got, r.said)
                time.sleep(0.02)

        wait(lambda: any("no answer" in x for x in r.said))
        api.waiting, api.down = [{"key": "x"}, launch("wait")], False  # a broken one does not hold up the next
        wait(lambda: "running" in api.states())
        wait(lambda: any(p == "/v1/runner/heartbeat" for p, _, _ in api.got))
    finally:
        end.set()
        t.join(20)
    assert (
        not t.is_alive() and api.states()[-1] == "stopped" and r.records["run-1"]["why"] == "the runner was shut down"
    )


def test_swint_not_answering_at_the_start(make, place):
    r, api = make()
    api.down = True
    r.take(launch(mode="live", usd=0.5))
    assert r.records["run-1"]["state"] == "failed" and not (place / "work" / "got.json").exists()
    api.down = False
    r.report()
    assert api.states() == ["failed"]


def test_a_start_that_fails_before_the_program_exists(make, place, monkeypatch):
    r, api = make()
    monkeypatch.setattr(runner, "Child", lambda *a: (_ for _ in ()).throw(ValueError("x")))
    r.take(launch(mode="live", usd=0.5))
    assert r.records["run-1"]["state"] == "failed" and r.records["run-1"]["why"] == "the program could not be started"


def test_configs_it_must_refuse(place):
    Setup(config(place))
    for listed, kw in (
        ({"command": ["python3", "run.py"]}, {}),
        ({"command": "/bin/sh -c x"}, {}),
        ({"command": []}, {}),
        ({"max_usd": None}, {}),
        ({"max_minutes": 0}, {}),
        ({"shell": True}, {}),
        ({"live": "yes"}, {}),
        ({"cwd": "work"}, {}),
        ({"change": {"runner.kind": ["live"]}}, {}),
        ({"change": {"types.nobody.n": {"min": 1, "max": 2}}}, {}),
        ({"change": {"types.researcher.prompt": {"min": 1, "max": 2}}}, {}),
        ({}, {"max_usd_per_day": None}),
        ({}, {"project": ""}),
        ({}, {"pins": ["x"]}),
        ({}, {"pins": []}),
        ({}, {"trust_console_launches": 1}),
        ({}, {"max_running": 0}),
        ({}, {"name": "A b"}),
        ({}, {"odd": 1}),
    ):
        with pytest.raises(ValueError):
            Setup(config(place, listed, **kw))
    for path, mode, word in (
        (place / "env", 0o640, "read by other users"),
        (place / "work" / "run.py", 0o777, "changed by other users"),
        (place / "work" / "t.json", 0o664, "changed by other users"),
        (place / "work", 0o777, "changed by other users"),
    ):
        was = path.stat().st_mode & 0o777
        path.chmod(mode)
        with pytest.raises(ValueError, match=word):
            Setup(config(place))
        path.chmod(was)
    (place / "env").write_text("OPENROUTER sk-secret\n")
    with pytest.raises(ValueError) as e:
        Setup(config(place))
    assert "sk-secret" not in str(e.value)


def test_who_can_change_what_it_runs(place, monkeypatch):
    """Every folder and symlink on the way counts, and the message names the one that is open."""

    def refused(command=None, **kw):
        with pytest.raises(ValueError, match="can be changed by other users") as e:
            Setup(config(place, {"command": command} if command else kw))
        return str(e.value)

    work = place / "work"
    # sticky will not do for the folder it works in
    for path, mode in ((place, 0o777), (place, 0o770), (work, 0o1777), (work / "run.py", 0o720)):
        was = path.stat().st_mode & 0o7777
        path.chmod(mode)
        assert f": {path} can be changed" in refused() and f"mode {mode:04o}" in refused()
        path.chmod(was)
    place.chmod(0o1777)  # like /tmp: others can add to it, but not replace what is ours
    Setup(config(place))
    place.chmod(0o700)

    away, link = place / "away", work / "link"
    away.mkdir(mode=0o700)
    (away / "real.py").write_text(PROGRAM)
    (away / "real.py").chmod(0o700)
    (away / "hop").symlink_to("real.py")
    link.symlink_to("../away/hop")
    Setup(config(place, {"command": [str(link)]}))
    away.chmod(0o777)
    assert f": {away} can be changed" in refused([str(link)]) and f": {away} can be changed" in refused(
        [str(work / "run.py"), str(away / "real.py")]
    )
    away.chmod(0o700)
    link.unlink()
    link.symlink_to("link")
    with pytest.raises((ValueError, OSError)):
        Setup(config(place, {"command": [str(link)]}))
    real = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real + 1)  # all of it belongs to somebody else
    assert f"owner {real}" in refused()


def test_fields():
    ok = {"type": "object", "properties": {"a": {"type": "string", "maxLength": 3}}}
    template.check_fields(ok)
    for s in (
        {"type": "string"},
        {"type": "string", "maxLength": 3, "pattern": "x"},
        {"$ref": "#"},
        {"type": "array", "items": {"type": "integer"}},
        {"type": "object"},
        {"type": "integer", "default": "x"},
        {"type": ["string"]},
        {"type": "boolean", "enum": [True]},
    ):
        with pytest.raises(ValueError):
            template.check_fields({"type": "object", "properties": {"a": s}})
    for s, good, bad in (
        ({"type": "integer", "minimum": 1, "maximum": 3}, (1, 3), (0, 4, 1.5, True, "1")),
        ({"type": "string", "enum": ["a"]}, ("a",), ("b", 1)),
        ({"type": "string", "format": "date"}, ("2026-12-31",), ("2026-13-01", "x")),
        ({"type": "array", "maxItems": 2, "items": {"type": "integer"}}, ([], [1, 2]), ([1, 2, 3], ["a"], 1)),
        ({"type": "integer", "const": 1}, (1,), (True, 2)),
    ):
        for v in good:
            template.check_value(s, v, "it")
        for v in bad:
            with pytest.raises(ValueError):
                template.check_value(s, v, "it")


def test_what_it_builds_fits_the_format():
    jsonschema = pytest.importorskip("jsonschema")
    from pathlib import Path

    spec = Path(__file__).resolve().parents[2] / "spec"
    raw = (spec / "examples" / "parallel-search.template.json").read_bytes()
    t, schema = template.load(raw), json.loads((spec / "swarm.schema.json").read_text())
    given = {
        k: {
            "string": "2026-12-31"
            if s.get("format") == "date"
            else (s.get("enum") or ["x" * max(3, s.get("minLength", 0))])[0],
            "integer": s.get("minimum", 1),
            "number": s.get("minimum", 1),
            "boolean": True,
            "array": [],
        }[s["type"]]
        for k, s in t["fields"]["properties"].items()
        if "default" not in s
    }
    for mode, usd in (("live", 0.5), ("dry-run", None)):
        built = template.build(
            t,
            {},
            {"name": "Trial", "fields": given, "change": {}, "mode": mode, "usd": usd, "minutes": 10},
            "run-01JFAB",
        )
        jsonschema.Draft202012Validator(schema).validate(built)


def test_what_is_missing_for_a_live_run(place):
    notes = lambda listed=None, records={}, **kw: " | ".join(Setup(config(place, listed, **kw)).live_notes(records))
    assert notes({"live": False}) == ""
    assert (
        notes().startswith("survey: this template file has not finished a dry run here yet")
        and "the spend caps rely on" in notes()
        and "abc def" not in notes()
    )
    assert "survey: this template file has finished a dry run here" in notes(records={"earlier": EARLIER})
    assert "a launch at its cap is refused" in notes({"max_usd": 3})
    (place / "env").write_text("MODEL_KEY=\n")
    assert "its env_file is empty" in notes()
    d = config(place)
    del d["templates"][0]["env_file"]
    assert "no env_file" in " ".join(Setup(d).live_notes({}))


def test_it_says_where_it_cannot_find_every_process(place, monkeypatch):
    """macOS has no /proc, so there a process that left its group is not found."""
    there = os.path.isdir
    monkeypatch.setattr(os.path, "isdir", lambda p: p != "/proc/self" and there(p))
    assert "stop such ones by hand" in " ".join(Setup(config(place, {"live": False})).live_notes({}))


def test_live_needs_a_dry_run_of_the_same_file(make, place):
    r, _ = make(dry=False)
    live, no = {"mode": "live", "usd": 0.1}, "this template has not finished a dry run on this runner yet; do one first"
    assert why(r, launch(run="run-1", **live)) == no
    r.take(launch("crash", "run-2"))
    assert over(r, "run-2")[0] == "failed" and why(r, launch(run="run-3", **live)) == no
    r.take(launch("done", "run-4"))
    assert over(r, "run-4")[0] == "finished"
    r.held.close()
    again, _ = make(dry=False)  # it is remembered after a restart
    again.take(launch("done", "run-5", **live))
    assert over(again, "run-5")[0] == "finished"
    assert not runner_config.rehearsed(again.records, "0" * 64)  # another file, or the same one changed


def test_the_command_line(place, capsys, monkeypatch):
    path = place / "runner.json"
    path.write_text(json.dumps(config(place)))
    path.chmod(0o600)
    monkeypatch.setattr(runner, "stored", lambda: {})
    cli.main(["runner", "--config", str(path), "--check"])
    said = capsys.readouterr().out
    assert (
        "survey 1.0.0: live or dry, at most $0.5 and 30 minutes" in said
        and "launches from the console are ON" in said
        and "note: the spend caps rely on" in said
    )
    for do, code in (("done", 0), ("garbage", 1)):
        with pytest.raises(SystemExit) as e:
            cli.main(["runner", "--config", str(path), "--try", "survey", "--fields", json.dumps({"do": do})])
        assert e.value.code == code, capsys.readouterr().out
    assert json.loads((place / "work" / "got.json").read_text())["start"]["swint"] is None
    path.chmod(0o666)
    with pytest.raises(SystemExit, match="changed by other users"):
        cli.main(["runner", "--config", str(path), "--check"])


OPEN = {
    **TEMPLATE,
    "swarm": {
        "runner": {"kind": "none"},
        "topology": {"preset": "custom", "types": [["researcher", "critic"]]},
        "types": [
            {"id": "researcher", "n": 3, "prompt": "Study {{topic}}.", "operator": ["message", "inject"]},
            {"id": "critic", "n": 1, "prompt": "Doubt.", "operator": ["inject"]},
            {"id": "judge", "n": 1, "prompt": "Judge."},
        ],
    },
}


@pytest.fixture
def talk(place, make, monkeypatch):
    (place / "work" / "t.json").write_text(json.dumps(OPEN))
    monkeypatch.setitem(globals(), "TEMPLATE", OPEN)

    def start(do="talk", **kw):
        r, api = make(**{"allow_inject": True, "operator_messages": {"seconds_between": 0}, **kw})
        r.take(launch(do))
        until(r, lambda: r.records["run-1"]["state"] == "running")
        return r, api

    return start


def test_an_answer_of_another_shape_does_not_end_the_runner(make):
    """As for a watch: the thread that talks to swint used to end on a list, or on JSON nested too deeply, and the
    runner never heard of a stop again."""

    class Stop:
        def __init__(self, n):
            self.n = n

        def wait(self, _):
            self.n -= 1
            return self.n < 0

    r, api = make()
    real, odd = (
        api.__call__,
        [lambda: [], lambda: {"commands": [5], "next": 1}, lambda: json.loads("[" * 100_000 + "]" * 100_000)],
    )

    def answer(method, path, body=None, key=None, **params):
        return odd.pop(0)() if path == "/v1/runner/commands" and odd else real(method, path, body, key, **params)

    r.api = answer
    r.talk(Stop(7), every=0)  # each failure also waits once, for Retry-After
    assert not odd and r.said == ["no answer from swint (TypeError); still trying", "swint answers again"], (
        odd,
        r.said,
    )


def told(to, text="look again", **kw):
    return command("message", {"to": to, "text": text}, **kw)


def as_(a, b, text="I agree", **kw):
    return command("inject", {"from": a, "to": b, "text": text}, **kw)


def receipts(api):
    got = [b["events"][0]["payload"] for p, b, _ in api.got if p == "/v1/ingest"]
    return [(p["status"], p.get("agent"), p["reason"]) for p in got]


def test_messages_from_the_operator(talk, place):
    r, api = talk()
    r.take(told({"agent": "researcher-2"}))
    r.take(told({"type": "researcher"}, "all of you"))
    r.take(as_("critic", "researcher-1"))
    heard = lambda: (
        [json.loads(x) for x in (place / "work" / "heard").read_text().splitlines()]
        if (place / "work" / "heard").exists()
        else []
    )  # noqa: E731
    until(r, lambda: len(heard()) == 3 and len(r.receipts) == 6)
    assert [(m["from"], m["to"], m["text"], m["by"]) for m in heard()] == [
        (None, ["researcher-2"], "look again", "op"),
        (None, ["researcher-1", "researcher-2", "researcher-3"], "all of you", "op"),
        ("critic", ["researcher-1"], "I agree", "op"),
    ]
    for c, reason in (
        (told({"agent": "critic"}), "the design does not let the operator write to critic"),
        (told({"type": "judge"}), "the design does not let the operator write to judge"),
        (told({"agent": "researcher-9"}), "there is no such agent"),
        (told({"type": "nobody"}), "there is no such type"),
        (as_("judge", "researcher-1"), "the design does not let the operator send messages as or to judge"),
        (as_("researcher-1", "researcher-2"), "researcher-1 has no channel to researcher-2"),
        (command("message", {"text": "to whom?"}), "it does not say for whom"),
        (as_("critic", "critic"), "malformed"),
        (as_("critic", "researcher-1", " "), "malformed"),
        (told({"agent": "a", "type": "b"}), "malformed"),
        (told({"agent": "researcher-1"}, "x" * 50_001), "50,001 characters, and a message has at most 50,000"),
        (told({"agent": "researcher-1"}, run="*"), "malformed"),
    ):
        assert why(r, c) == reason
    r.report()
    assert api.got[[p for p, _, _ in api.got].index("/v1/runner/runs/run-1/state", 3)][1]["takes"] == [
        "message",
        "inject",
    ]
    r.take(command("stop", {}))
    over(r)
    r.report()
    # only the first was told of
    assert sorted(x for x in receipts(api) if x[0] == "undelivered") == [
        ("undelivered", f"researcher-{i}", "the run ended first") for i in (2, 3)
    ]
    assert (
        [x[0] for x in receipts(api)].count("taken") == 3
        and api.states()[-1] == "stopped"
        and api.got[-1][0].endswith("/state")
    )


def test_what_a_machine_allows(talk, make):
    r, _ = talk(allow_inject=False, operator_messages={"seconds_between": 5, "per_run": 2})
    now = [100.0]
    r.children["run-1"].clock = lambda: now[0]
    r.children["run-1"].begun = 100.0
    assert (
        not {"allow_inject", "batches"} & set(r.s.public())
        and why(r, as_("critic", "researcher-1")) == "sending as an agent is turned off on this runner"
    )
    r.take(told({"agent": "researcher-1"}))
    assert why(r, told({"agent": "researcher-2"})) == "only one message every 5 seconds here"
    now[0] += 5
    r.take(told({"agent": "researcher-2"}))
    now[0] += 5
    assert why(r, told({"agent": "researcher-2"})) == "more than the 2 messages a run may get from the operator here"
    for bad in (
        {"allow_inject": 1},
        {"operator_messages": 5},
        {"operator_messages": {"per_run": True}},
        {"operator_messages": {"per_run": -1}},
        {"operator_messages": {"every": 1}},
        {"operator_messages": {"seconds_between": -1}},
    ):
        with pytest.raises(ValueError):
            make(folder="other", **bad)


def test_without_limits_of_the_owner(talk, place):
    r, api = talk(operator_messages={})
    for i in range(120):
        r.take(told({"agent": "researcher-2"}, "x" * 50_000 if i == 60 else f"{i}"))
    heard = place / "work" / "heard"
    until(r, lambda: heard.exists() and len(heard.read_text().splitlines()) == 120)
    L = [json.loads(x)["text"] for x in heard.read_text().splitlines()]
    assert (
        len(L[60]) == 50_000
        and L[61] == "61"
        and sum(x[1] == "taken" for x in [(0, x[2]) for x in r.receipts] or [])
        + sum(x[0] == "taken" for x in receipts(api))
        == 120
    )


def test_one_text_along_several_lines(talk, place):
    r, api = talk(operator_messages={"seconds_between": 5, "per_run": 8})
    assert r.s.public()["batches"] is True
    now, child, B, C = [100.0], r.children["run-1"], client.ulid(), client.ulid()
    child.clock, child.begun = lambda: now[0], 100.0
    send = lambda to, batch=B, text="I agree", a="critic": command(
        "inject", {"from": a, "to": to, "text": text, "batch": batch}
    )  # noqa: E731
    for i in (1, 2, 3):
        r.take(send(f"researcher-{i}"))
    r.take(send("critic", a="researcher-1"))  # the other way is another line
    heard = place / "work" / "heard"
    until(r, lambda: heard.exists() and len(heard.read_text().splitlines()) == 4 and len(r.receipts) >= 4)
    soon = "only one message every 5 seconds here"
    for c, reason in (
        (send("researcher-1"), "that edge had this message already"),
        (send("critic", a="researcher-2", text="other"), "a batch has one text"),
        (send("researcher-1", C), soon),
        (as_("critic", "researcher-1"), soon),
        (told({"agent": "researcher-1"}), soon),
        (send("researcher-1", "x"), "malformed"),
        (send("researcher-1", 5), "malformed"),
        (send("researcher-1", None), "malformed"),
        (command("message", {"to": {"agent": "researcher-1"}, "text": "x", "batch": B}), "malformed"),
    ):
        assert why(r, c) == reason
    now[0] += 4.9
    assert why(r, send("researcher-1", C)) == soon  # counted from the last of the batch
    r.take(send("critic", a="researcher-2"))  # within a minute
    now[0] += 56
    assert why(r, send("critic", a="researcher-3")) == "that batch is over"
    r.take(send("researcher-1", C))
    r.take(send("researcher-2", C))
    assert why(r, send("critic", B, a="researcher-3")) == soon  # an earlier batch is nothing special any more
    child.batch["pairs"] |= {("x", str(i)) for i in range(18)}
    assert why(r, send("researcher-3", C)) == "a batch has at most 20 edges"
    child.batch["pairs"] = {("x", "y")}
    r.take(send("researcher-3", C))
    assert (
        why(r, send("critic", C, a="researcher-1")) == "more than the 8 messages a run may get from the operator here"
    )


def test_a_program_that_takes_none_or_lies(talk, make):
    r, _ = talk("wait")
    assert why(r, told({"agent": "researcher-1"})) == "this template does not take messages"


def test_word_of_a_message_it_never_got(talk):
    r, _ = talk("lie")
    r.take(told({"agent": "researcher-1"}))
    assert over(r) == ("failed", "the program sent word of a message that it was not given, or twice")


# ---------- the model gateway (docs/gateway.md)


@pytest.fixture
def priced(make, place, monkeypatch):
    from test_gateway import Upstream

    up = Upstream(cost=0.1)
    up.how = {"finish_reason": "length"}
    monkeypatch.setitem(gateway.PROVIDERS, "openrouter", up.url)
    keys = place / "keys"
    keys.write_text("OPENROUTER=sk-or-real\n")
    keys.chmod(0o600)
    # so that ten tokens can cost the 0.1 that the stand-in takes
    section = {
        "env_file": str(keys),
        "keys": {"openrouter": "OPENROUTER"},
        "models": {"openrouter:lab/small": {"input": 1, "output": 10_000}},
    }
    yield lambda **kw: make({"gateway": True}, gateway=section, **kw)
    up.close()


def notes(api):
    return [
        b["events"][0]["payload"]["summary"]
        for p, b, _ in api.got
        if p == "/v1/ingest" and b["events"][0]["kind"] == "annotation"
    ]


def test_spend_is_what_the_gateway_measured(priced, place):
    r, api = priced()
    live = {"mode": "live", "usd": 0.5}
    r.take(launch("calls lie", **live))
    assert over(r) == ("finished", None) and r.committed() == pytest.approx(0.1)  # not the 0.4 it claims
    r.report()
    (sent,) = [b["calls"] for p, b, _ in api.got if p.endswith("/calls")]
    assert [(c["agent"], c["provider"], c["model"], c["cost_usd"], c["cost_source"]) for c in sent] == [
        ("researcher-1", "openrouter", "lab/small", 0.1, "provider")
    ]
    (kept,) = [json.loads(x) for x in next((place / "state" / "runs").glob("*/calls.jsonl")).read_text().splitlines()]
    assert kept["finish_reason"] == "length" and kept == sent[0]
    assert notes(api) == [
        "The template reports $0.4000, but swint measured $0.1000. Some calls may have gone around the gateway"
    ]
    end = next(b for p, b, _ in api.got if p.endswith("/state") and b["state"] == "finished")
    assert end["spent"] == 0.1 and end["measured"] is True
    got = (place / "work" / "got.json").read_text()
    # its other variables are still there
    assert "sk-or-real" not in got + json.dumps(api.got) + json.dumps(r.s.public()) and "abc def" in got
    r.take(launch("done", "run-2", **live))  # no call at all: it cost nothing, and that is known
    assert over(r, "run-2")[0] == "finished" and r.committed() == pytest.approx(0.1)
    r.take(launch("calls", "dry"))
    assert over(r, "dry")[0] == "failed"  # a dry run has no gateway


def test_the_cap_holds_whatever_the_program_says(priced, place, monkeypatch):
    monkeypatch.setattr(runner_child, "GRACE", 0.2)
    r, api = priced()
    r.take(launch("calls all", mode="live", usd=0.5))
    # a fifth call of 0.1 and a little might not fit
    assert over(r) == ("stopped", "reached its spend cap") and r.records["run-1"]["spent"] == pytest.approx(0.4)
    r.report()
    assert sum(c["cost_usd"] for p, b, _ in api.got if p.endswith("/calls") for c in b["calls"]) == pytest.approx(0.4)
    assert [n[:30] for n in notes(api)] == ["This run has spent 80% of its ", "This run has reached its cap o"]
    paths = [p.rsplit("/", 1)[1] + (f" {b['state']}" if p.endswith("/state") else "") for p, b, _ in api.got]
    assert paths.index("state stopped") > max(i for i, p in enumerate(paths) if p in ("calls", "ingest"))


def test_calls_outlive_a_crash(priced, make, place):
    r, _ = priced()
    r.take(launch("calls all", mode="live", usd=0.5))
    until(r, lambda: r.measured)
    for c in list(r.children.values()):
        runner_child._signal_all(c.r["mark"], 9, c.p.pid)
        c.gateway.stop()
    with open(place / "state" / "runs" / "run-1" / "calls.jsonl", "a") as f:
        f.write('{"id": "cut o')
    r.held.close()
    r.children.clear()
    again, api = priced()
    again.report()
    assert [c["id"] for p, b, _ in api.got if p.endswith("/calls") for c in b["calls"]][:1] == [
        r.measured[0][1]["id"]
    ] and again.committed() == pytest.approx(0.5)


def test_configs_of_the_gateway(place):
    keys = place / "keys"
    keys.write_text("K=sk-or-real\n")
    keys.chmod(0o600)
    ok = {
        "env_file": str(keys),
        "keys": {"openrouter": "K", "openai": "NONE"},
        "models": {"openrouter:a/b": {"input": 1, "output": 2}, "openai:small": {"input": 0.02, "output": 0}},
    }
    on = {"gateway": True}
    assert set(Setup(config(place, on, gateway=ok)).gateway.keys()) == {"openrouter"}
    said = " ".join(Setup(config(place, on, gateway=ok)).live_notes({}))
    assert (
        "rely on what the template reports" not in said
        and "limit at the model provider" in said
        and "sk-or-real" not in said
    )
    keys.write_text("K=\n")
    said = " ".join(Setup(config(place, on, gateway=ok)).live_notes({}))
    assert (
        "no key for openrouter, which survey may call in live runs. Add it with: swint key add openrouter" in said
        and "swint key add openai" in said
    )
    keys.write_text("K='abc def'\n")  # the same key as in the template's own env file
    with pytest.raises(ValueError, match="holds a key of the gateway") as e:
        Setup(config(place, on, gateway=ok))
    assert "abc def" not in str(e.value)
    Setup(config(place, gateway=ok))  # a template without it may
    keys.write_text("K=sk-or-real\n")
    for listed, g in (
        (on, None),
        ({"gateway": 1}, ok),
        (on, {**ok, "keys": {"other": "K"}}),
        (on, {**ok, "models": {}}),
        (on, {**ok, "odd": 1}),
        (on, {**ok, "env_file": "keys"}),
        (on, {**ok, "models": {"openrouter:a/b:online": {"input": 1, "output": 1}}}),
        (on, {**ok, "models": {"openrouter:a/b": {"input": 0, "output": 1}}}),
        (on, {**ok, "keys": {"openrouter": "sk-or-v1"}}),
    ):
        with pytest.raises(ValueError):
            Setup(config(place, listed, **({"gateway": g} if g else {})))
    keys.chmod(0o640)
    with pytest.raises(ValueError, match="read by other users"):
        Setup(config(place, on, gateway=ok))


def test_prices_for_long_prompts_and_cache_reads():
    ok = {"input": 1, "output": 5}
    long = {"over": 1000, "input": 2, "output": 10}
    good = lambda p, **kw: runner_config._prices({"anthropic:m": p}, ("anthropic",), "gateway", **kw)
    for p in (
        ok,
        {**ok, "cache_read": 0},
        {**ok, "long": long},
        {**ok, "cache_read": 0.05, "long": {**long, "cache_read": 0.1}},
    ):
        good(p, more=True)
    for p in (
        {**ok, "cache_read": -1},
        {**ok, "cache_read": "x"},
        {**ok, "cache_read": None},
        {**ok, "long": {}},
        {**ok, "long": 5},
        {**ok, "long": {**long, "over": 0}},
        {**ok, "long": {**long, "input": 0.5}},
        {**ok, "long": {**long, "odd": 1}},
        {"long": long},
        {**ok, "odd": 1},
    ):
        with pytest.raises(Exception, match="gateway: anthropic:m"):
            good(p, more=True)
    for p in ({**ok, "cache_read": 1}, {**ok, "long": long}):  # a design has only the two
        with pytest.raises(Exception, match="gateway: anthropic:m"):
            good(p)


def test_a_model_that_needs_a_price_for_long_prompts_is_named(place):
    ok = {"input": 1, "output": 5}
    said = lambda models: " ".join(Setup(config(place, None, gateway={"models": models})).live_notes({}))
    notes = said(
        {
            "anthropic:claude-haiku-5-5": ok,
            "google:gemini-3.1-pro-preview": ok,
            "anthropic:claude-opus-5-5": ok,
            "openai:gpt-6.2-sol": ok,
            "openai:gpt-5.4-mini": ok,
        }
    )
    assert (
        "openai:gpt-6.2-sol costs more for prompts of more than 272,000 tokens" in notes
        and "gpt-5.4-mini costs more" not in notes
    )
    assert (
        "anthropic:claude-haiku-5-5 costs more for prompts of more than 100,000 tokens" in notes
        and "google:gemini-3.1-pro-preview costs more for prompts of more than 200,000" in notes
        and "claude-opus-5-5 costs more" not in notes
    )
    assert "costs more" not in said(
        {"anthropic:claude-haiku-5-5": {**ok, "long": {"over": 100000, "input": 5, "output": 25}}}
    )


def test_prices_that_are_too_low_are_said(priced):
    r, api = priced()
    r.s.gateway.models["openrouter:lab/small"] = {"input": 1, "output": 2}
    r.take(launch("calls", mode="live", usd=0.5))
    assert over(r)[0] == "finished"
    r.report()
    (said,) = notes(api)
    assert said.startswith("A call to lab/small cost more than the highest price listed")


def test_a_key_that_was_added_is_told(make, place):
    """By the provider's name only, and only when something changed."""
    r, api = make(
        gateway={"models": {"anthropic:claude-x": {"input": 4, "output": 20}}, "env_file": str(place / "later")}
    )
    told = lambda: [b["providers"] for p, b, m in api.got if p == "/v1/runner"]  # noqa: E731
    r.announce()
    r.announce()
    assert told() == [[]]
    (place / "later").write_text("ANTHROPIC_API_KEY=sk-ant-x\n")
    (place / "later").chmod(0o600)
    r.announce()
    r.announce()
    assert told() == [[], ["anthropic"]] and "sk-ant-x" not in json.dumps([b for _, b, _ in api.got])


def gives(api, r, key="sk-or-v1-stored", usd=0.5, project="p1", run="run-1", no=None):
    """The fake swint hands out a stored key as the key service would, or refuses with `no`."""
    from swint import sealed

    was, asked = api.__class__.__call__, []

    class Giving(api.__class__):
        def __call__(self, method, path, body=None, key=None, **params):
            if path.endswith("/stored-key"):
                asked.append((path, body))
                if no:
                    raise (
                        no
                        if isinstance(no, Exception)
                        else urllib.error.HTTPError(path, 409, "", {}, io.BytesIO(json.dumps({"detail": no}).encode()))
                    )
                blob = sealed.seal(
                    sealed.public_of(r.seal),
                    sealed.for_run(project, run, "lab", body["provider"], ID),
                    json.dumps({"key": give, "receipt": "ab" * 32, "usd": usd}).encode(),
                )
                return {"id": ID, "label": "Lab", "sealed": b64(blob)}
            return was(self, method, path, body, key=key, **params)

    give, ID = key, "01JFABCDEFGHJKMNPQRSTVWXYZ"
    api.__class__ = Giving
    return asked


live = lambda: launch(mode="live", usd=0.5)  # noqa: E731
MODELS = {"openrouter:lab/small": {"input": 1, "output": 2}}


def test_a_stored_key_for_a_live_run(make, place):
    """It goes into the gateway's memory and nowhere else, and what the run has cost goes back with the proof that came
    with it."""
    from swint import sealed

    (place / "env").write_text("")
    r, api = make(
        {"gateway": True}, gateway={"models": MODELS, "env_file": str(place / "env")}, stored_keys=["openrouter"]
    )
    r.announce()
    about = next(b for p, b, _ in api.got if p == "/v1/runner")
    assert (
        about["stored_keys"] == ["openrouter"]
        and about["providers"] == []
        and sealed.parse(about["seal_key"], sealed.RUNNER) == sealed.public_of(r.seal)
        and (r.folder / "seal.key").stat().st_mode & 0o777 == 0o600
    )
    asked, opened = gives(api, r, usd=0.3), []
    real = gateway.Gateway.__init__

    def spy(self, usd, connections, *a, **k):
        opened.append((usd, connections))
        real(self, usd, connections, *a, **k)

    gateway.Gateway.__init__ = spy
    try:
        r.take(live())
        # every step is told, as in real life
        until(r, lambda: api.states() == ["accepted", "running", "finished"] or r.report())
    finally:
        gateway.Gateway.__init__ = real
    over(r)
    r.report()
    # less, as the key has no more left
    assert asked == [("/v1/runner/runs/run-1/stored-key", {"provider": "openrouter"})] and opened == [
        (0.3, {"openrouter": ("openrouter", "sk-or-v1-stored")})
    ]
    told = [(b, r) for p, b, r in api.got if p.endswith("/stored-key/spent")]
    assert len(told) == 1 and told[0][0] == {
        "key": "01JFABCDEFGHJKMNPQRSTVWXYZ",
        "usd": "0",
        "mac": sealed.receipt("ab" * 32, "run-1", "01JFABCDEFGHJKMNPQRSTVWXYZ", "0"),
    }
    r.report()
    assert len([1 for p, _, _ in api.got if p.endswith("/stored-key/spent")]) == 1
    everything = json.dumps([b for _, b, _ in api.got] + r.said) + "".join(
        f.read_text(errors="replace") for f in r.folder.rglob("*") if f.is_file()
    )
    assert "sk-or-v1-stored" not in everything and ("ab" * 32) not in json.dumps([b for _, b, _ in api.got])
    start = json.loads((place / "work" / "got.json").read_text())["start"]
    assert start["limits"]["usd"] == 0.3 and r.records["run-1"]["usd"] == 0.3


def test_without_the_key_nothing_starts(make, place):
    (place / "env").write_text("")
    kw = {"gateway": {"models": MODELS, "env_file": str(place / "env")}, "stored_keys": ["openrouter"]}
    for i, (no, more, why) in enumerate(
        (
            ("lab is not enrolled for stored keys", {}, "no key for openrouter: lab is not enrolled for stored keys"),
            (OSError("down"), {}, "swint gave none that can be used (OSError)"),
            (None, {"run": "run-2"}, "gave none that can be used (ValueError)"),
            (None, {"usd": -1}, "gave none that can be used (ValueError)"),
            (None, {"key": "a\nb"}, "gave none that can be used"),
        )
    ):
        r, api = make({"gateway": True}, folder=f"s{i}", **kw)
        gives(api, r, no=no, **more)
        r.take(live())
        x = r.records["run-1"]
        assert (x["state"], r.children, r.committed()) == ("refused", {}, 0) and why in x["why"], x["why"]
        r.report()
        assert (
            api.states() == ["accepted", "refused"]
            and not (place / "work" / "got.json").exists()
            and not [1 for p, _, _ in api.got if p.endswith("/spent")]
        )


def test_when_no_stored_key_is_asked_for(make, place):
    """A key on the machine goes first, a dry run needs none, and an owner who did not allow it is never sent one."""
    models = {"models": MODELS, "env_file": str(place / "keys")}
    (place / "keys").write_text("OPENROUTER_API_KEY=sk-or-mine\n")
    (place / "keys").chmod(0o600)
    for i, (listed, kw, m) in enumerate(
        (
            ({"gateway": True}, {"stored_keys": ["openrouter"]}, live),
            ({"gateway": True}, {}, live),
            ({}, {"stored_keys": ["openrouter"]}, live),
            ({"gateway": True}, {"stored_keys": ["openrouter"]}, launch),
        )
    ):
        r, api = make(listed, folder=f"t{i}", gateway=models, **kw)
        asked = gives(api, r)
        r.take(m())
        over(r)
        assert asked == [] and r.records["run-1"]["state"] == "finished", i
        assert (r.seal is None) == (not kw)
    for bad in (["anthropic"], ["openrouter"] * 2, "openrouter", [1], True):
        with pytest.raises(ValueError, match="stored_keys"):
            Setup(config(place, gateway=models, stored_keys=bad))
