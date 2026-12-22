"""The key service against a stand-in for the provider. No real key and no real call."""

import base64
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
sys.path[:0] = [str(ROOT / "client"), str(ROOT / "keyservice"), str(ROOT / "client" / "tests")]

from starlette.testclient import TestClient  # noqa: E402
from swint import keys as providers  # noqa: E402
from swint import sealed  # noqa: E402
from swint.commands import pin_of  # noqa: E402
from swint_keys import __main__ as cli  # noqa: E402
from swint_keys.app import app  # noqa: E402
from test_commands import Signer  # noqa: E402

S, P, TOKEN, KEY, KEY2 = (
    Signer(),
    "0f0e0d0c-0000-4000-8000-000000000001",
    "t" * 40,
    "sk-or-v1-" + "a" * 40 + "WXYZ",
    "sk-or-v1-" + "b" * 40 + "QRST",
)
K, K2 = "01JF" + "A" * 22, "01JF" + "B" * 22
DESIGN = json.dumps({"types": [{"model": {"provider": "openrouter", "id": "m", "connection": "openrouter"}}]})
SHA = hashlib.sha256(DESIGN.encode()).hexdigest()


class World:
    def __init__(self, folder, monkeypatch):
        self.at, self.n, self.lines, self.asked, self.answer = (
            time.time(),
            0,
            [],
            [],
            {"limit": 25, "left": 20, "reset": "monthly", "used": 5, "budget": False},
        )
        self.env = {
            "SWINT_KEYS_SECRET_A": "11" * 32,
            "SWINT_KEYS_TOKEN": TOKEN,
            "SWINT_KEYS_PINS": pin_of(S.public),
            "SWINT_KEYS_PEOPLE": "Op@example.com",
            "SWINT_KEYS_FOLDER": str(folder),
        }
        self.folder, self.seed = folder, os.urandom(96)
        self.machine = sealed.public_of(self.seed)

        def ask(provider, key):
            self.asked.append((provider, key))
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        monkeypatch.setattr(providers, "ask", ask)
        self.start()

    def start(self, **env):
        self.env.update(env)
        self.app = app(self.env, now=lambda: self.at, log=self.lines.append)
        self.c, self.service = TestClient(self.app), self.app.state.service

    def post(self, path, d, token=TOKEN):
        r = self.c.post(path, json=d, headers={"Authorization": f"Bearer {token}"})
        return r.status_code, r.json()

    def sign(self, op, args, run="keys", signer=S, life=60_000, **kw):
        self.n += 1
        now = int(self.at * 1000)
        return {
            "command": signer(
                raw=json.dumps(
                    {
                        "id": f"01JF{self.n:022d}",
                        "project": P,
                        "run": run,
                        "op": op,
                        "args": args,
                        "by": "op@example.com",
                        "reason": "",
                        "issued": now,
                        "expires": now + life,
                        **kw,
                    }
                ).encode()
            ),
            "control_key": signer.text,
        }

    def change(self, do, id=K, key=KEY, sealed_for=None, **args):
        more, kw = {}, {k: args.pop(k) for k in ("signer", "by", "project", "life") if k in args}
        if do in ("add", "replace"):
            public = sealed.parse(self.post("/list", {"project": P})[1]["public"], sealed.SERVICE)
            blob = sealed.seal(
                public,
                sealed_for or sealed.for_service(kw.get("project", P), id, args.get("provider", "openrouter")),
                key.encode(),
            )
            args["sealed_sha256"], more = hashlib.sha256(blob).hexdigest(), {"sealed": base64.b64encode(blob).decode()}
        if do == "add":
            args = {"provider": "openrouter", "label": "Lab", "runners": ["lab"], "usd": None, **args}
        return self.post("/change", {**self.sign("stored-key", {"do": do, "id": id, **args}, **kw), **more})

    def deliver(
        self, run="run-1", usd=0.5, life=60_000, provider="openrouter", design=DESIGN, machine=None, signer=S, **args
    ):
        a = {"runner": "lab", "design_sha256": SHA, "name": "Night", "mode": "live", "usd": usd, "minutes": 5, **args}
        return self.post(
            "/deliver",
            {
                **self.sign("launch", a, run, signer, life),
                "provider": provider,
                "design": design,
                "runner_key": sealed.text_of(machine or self.machine, sealed.RUNNER),
            },
        )

    def opened(self, d, run="run-1", runner="lab"):
        return json.loads(
            sealed.unseal(
                self.seed, sealed.for_run(P, run, runner, "openrouter", d["id"]), base64.b64decode(d["sealed"])
            )
        )

    def cli(self, *args):
        out = []
        cli.main(list(args), self.env, out.append)
        return "\n".join(out)

    def keys(self):
        return self.post("/list", {"project": P})[1]["keys"]


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_from_adding_a_key_to_a_run(w):
    assert w.change("add", label=" Lab key ") == (200, {"id": K}) and w.asked == [("openrouter", KEY)]
    (k,) = w.keys()
    assert (k["label"], k["tail"], k["runners"], k["usd"], k["spent"], k["used"], k["added_by"], k["readable"]) == (
        "Lab key",
        "WXYZ",
        ["lab"],
        None,
        0,
        None,
        "op@example.com",
        True,
    ) and k["about"] == {**w.answer, "works": True}
    assert w.deliver() == (409, {"detail": "lab is not enrolled for stored keys"})
    w.cli("enroll", P, "lab", sealed.sha(w.machine))
    assert sealed.sha(w.machine) in w.cli("list")
    status, d = w.deliver()
    got = w.opened(d)
    assert status == 200 and got["key"] == KEY and got["usd"] == 0.5 and set(d) == {"id", "label", "sealed"}
    assert w.keys()[0]["used"] == w.at and w.keys()[0]["spent"] == 0.5  # in full until the runner says what it was
    assert w.deliver() == (409, {"detail": "that run was already given its key"})
    say = lambda usd, secret=got["receipt"], run="run-1": w.post(
        "/spent", {"project": P, "run": run, "key": K, "usd": usd, "mac": sealed.receipt(secret, run, K, usd)}
    )  # noqa: E731
    assert (
        say("0.01", "00" * 32)[0] == say("0.01", run="run-2")[0] == say("-1")[0] == say("nan")[0] == say("x")[0] == 409
        and w.keys()[0]["spent"] == 0.5
    )
    assert say("0.12")[0] == 200 and say("0.01")[0] == 200 and w.keys()[0]["spent"] == 0.12  # the first word counts
    everything = json.dumps([w.lines, w.keys()]) + (w.folder / "keys.db").read_bytes().decode("latin-1")
    assert (
        KEY not in everything
        and KEY[:-4][-12:] not in everything
        and got["receipt"] not in everything
        and "11" * 32 not in everything
    )
    assert [json.loads(x)["did"] for x in w.lines] == ["started", "add", "deliver", "spent"]
    assert (
        sorted(f.name for f in w.folder.iterdir()) == ["keys.db"]
        and (w.folder / "keys.db").stat().st_mode & 0o777 == 0o600
    )


def test_nothing_returns_a_key(w):
    w.change("add")
    for path in ("/list", "/change", "/deliver", "/spent"):
        assert (
            w.post(path, {}, token="x" * 40)[0] == 401
            and w.c.get(path, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 405
        )
        assert KEY not in w.c.post(path, content=b"[", headers={"Authorization": f"Bearer {TOKEN}"}).text
    assert w.c.get("/healthz").json() == {"ok": True} and w.c.get("/keys").status_code == 404
    assert (
        w.c.post(
            "/list", content=b"x" * (2 * 1024 * 1024 + 1), headers={"Authorization": f"Bearer {TOKEN}"}
        ).status_code
        == 413
    )


def test_who_may_store_a_key(w):
    no = lambda **kw: w.change("add", **kw)[1]["detail"]  # noqa: E731
    assert (
        "unknown key" in no(signer=Signer(b"\x07" * 32))
        and no(by="somebody@example.com") == "stored keys are not open to this account yet"
        and "lives too long" in no(life=3600_000)
    )
    assert (
        "this is not what was signed"
        in w.post(
            "/change",
            {
                **w.sign(
                    "stored-key",
                    {
                        "do": "add",
                        "id": K,
                        "provider": "openrouter",
                        "label": "x",
                        "runners": [],
                        "usd": None,
                        "sealed_sha256": "0" * 64,
                    },
                ),
                "sealed": "AAAA",
            },
        )[1]["detail"]
    )
    assert "sealed for another one" in no(
        sealed_for=sealed.for_service(P, K2, "openrouter")
    ) and "sealed for another one" in no(sealed_for=sealed.for_service("other", K, "openrouter"))
    assert no(provider="openai") == "keys of openai cannot be stored yet"
    for bad in ("sk-ant-" + "a" * 40, "short", "sk-or-" + "a" * 30 + " b", "sk-or-é" + "a" * 40):
        assert w.change("add", key=bad)[0] == 409
    assert w.asked == []
    w.answer = ValueError("openrouter doesn't accept this key.")
    assert no() == "openrouter doesn't accept this key. Nothing was saved"
    w.answer = providers.Unknown("openrouter answered HTTP 500")
    assert no() == "openrouter answered HTTP 500. Nothing was saved" and w.keys() == []
    for bad in (
        {"usd": 0},
        {"usd": "5"},
        {"runners": ["a", "a"]},
        {"runners": ["A b"]},
        {"label": " "},
        {"label": "a\nb"},
        {"more": 1},
    ):
        assert "malformed" in no(**bad), bad
    assert w.post("/change", w.sign("stop", {}))[0] == 409
    d = w.sign("stored-key", {"do": "remove", "id": K})
    assert (
        w.post("/change", {**d, "control_key": None})[0]
        == w.post("/change", {"command": None})[0]
        == w.post("/change", {"command": d})[0]
        == 409
    )


def test_a_signed_command_counts_once(w):
    w.change("add")
    d = w.sign("stored-key", {"do": "rules", "id": K, "runners": [], "usd": 3})
    assert w.post("/change", d)[0] == 200 and w.change("rules", runners=["lab"], usd=None)[0] == 200
    assert w.post("/change", d) == (409, {"detail": "this was already done"}) and w.keys()[0]["runners"] == ["lab"]
    w.at += 61
    assert "expired" in w.post("/change", d)[1]["detail"]


def test_replacing_and_removing(w):
    w.change("add", usd=2)
    w.cli("enroll", P, "lab", sealed.sha(w.machine))
    w.deliver("run-0")
    assert w.change("replace", key=KEY2)[0] == 200
    (k,) = w.keys()
    assert (k["tail"], k["usd"], k["spent"], k["used"]) == ("QRST", 2, 0.5, None) and w.opened(w.deliver()[1])[
        "key"
    ] == KEY2
    assert w.change("add", id=K2) == (
        409,
        {"detail": "lab already uses the key Lab for openrouter. A machine can use one for each provider"},
    )
    assert (
        w.change("add", id=K2, runners=["other"])[0] == 200
        and w.change("rules", id=K2, runners=["lab"], usd=None)[0] == 409
    )
    raw = sqlite3.connect(w.folder / "keys.db").execute("select wrapped, kept from keys where id = ?", (K,)).fetchone()
    assert (
        w.change("remove", project="another")[0] == 409
        and w.change("remove")[0] == 200
        and w.change("remove")[1]["detail"] == "there is no such key"
    )
    left = (w.folder / "keys.db").read_bytes()
    assert raw[0] not in left and raw[1] not in left  # overwritten, not only forgotten
    assert [k["id"] for k in w.keys()] == [K2] and "no stored key of openrouter is for lab" in w.deliver("run-2")[1][
        "detail"
    ]


def test_what_a_delivery_needs(w):
    w.change("add")
    w.cli("enroll", P, "lab", sealed.sha(w.machine))
    no = lambda **kw: w.deliver(**kw)[1]["detail"]  # noqa: E731
    assert (
        "only for a live run" in no(mode="dry-run", usd=None)
        and "unknown key" in no(signer=Signer(b"\x07" * 32))
        and "not the one that was signed" in no(design=DESIGN + " ")
    )
    assert (
        "calls no model of openai" in no(provider="openai")
        and "not enrolled" in no(runner="other")
        and "with the key that it has now" in no(machine=sealed.public_of(os.urandom(96)))
    )
    assert w.post("/deliver", {**w.sign("launch", {"runner": "lab"}, "run-1"), "provider": "openrouter"})[0] == 409
    late = w.sign(
        "launch",
        {"runner": "lab", "design_sha256": SHA, "name": "Night", "mode": "live", "usd": 1, "minutes": 5},
        "run-9",
    )
    more = {"provider": "openrouter", "design": DESIGN, "runner_key": sealed.text_of(w.machine, sealed.RUNNER)}
    assert (
        w.post("/deliver", {**late, **more, "runner_key": "x"})[1]["detail"]
        == "that machine has not said what to seal a key for"
    )
    w.at += 121
    assert "expired" in w.post("/deliver", {**late, **more})[1]["detail"]
    w.cli("withdraw", P, "lab")
    assert "not enrolled" in no()
    template = {
        "runner": "lab",
        "template": "survey",
        "template_sha256": SHA,
        "name": "x",
        "fields": {},
        "change": {},
        "mode": "live",
        "usd": 1,
        "minutes": 5,
    }
    w.cli("enroll", P, "lab", sealed.sha(w.machine))
    assert (
        w.post(
            "/deliver",
            {**w.sign("launch", template, "run-5"), "provider": "openrouter", "runner_key": more["runner_key"]},
        )[0]
        == 200
    )


def test_a_limit_for_each_month(w):
    w.at = 1797000000.0  # 2026-12-11
    w.change("add", usd=1.2)
    w.cli("enroll", P, "lab", sealed.sha(w.machine))
    caps = [w.opened(w.deliver(f"run-{i}")[1], f"run-{i}") for i in range(3)]
    assert [c["usd"] for c in caps] == [0.5, 0.5, 0.2]  # what is left goes along
    assert w.deliver("run-3") == (409, {"detail": "the limit of the stored key Lab, $1.2 a month, is used up"})
    w.post(
        "/spent",
        {
            "project": P,
            "run": "run-0",
            "key": K,
            "usd": "0.1",
            "mac": sealed.receipt(caps[0]["receipt"], "run-0", K, "0.1"),
        },
    )
    assert w.opened(w.deliver("run-3")[1], "run-3")["usd"] == 0.4
    w.at += 25 * 86400
    assert w.keys()[0]["spent"] == 0 and w.opened(w.deliver("run-4")[1], "run-4")["usd"] == 0.5


def test_a_new_key_for_the_service(w):
    w.change("add")
    w.cli("enroll", P, "lab", sealed.sha(w.machine))
    first, pin = w.opened(w.deliver("run-0")[1], "run-0"), w.cli("pin")
    old = sealed.parse(w.post("/list", {"project": P})[1]["public"], sealed.SERVICE)
    assert pin == sealed.PIN + sealed.sha(old)
    w.start(SWINT_KEYS_SECRET_B="22" * 32, SWINT_KEYS_SECRET_USE="B")
    assert (
        json.loads(w.lines[-1])["wrapped_anew"] == 1 and w.cli("pin") != pin and w.opened(w.deliver()[1])["key"] == KEY
    )
    # from before the change
    assert (
        w.post(
            "/spent",
            {
                "project": P,
                "run": "run-0",
                "key": K,
                "usd": "0.1",
                "mac": sealed.receipt(first["receipt"], "run-0", K, "0.1"),
            },
        )[0]
        == 200
    )
    blob = sealed.seal(old, sealed.for_service(P, K2, "openrouter"), KEY2.encode())  # a page that was open all the time
    assert (
        w.post(
            "/change",
            {
                **w.sign(
                    "stored-key",
                    {
                        "do": "add",
                        "id": K2,
                        "provider": "openrouter",
                        "label": "x",
                        "runners": [],
                        "usd": None,
                        "sealed_sha256": hashlib.sha256(blob).hexdigest(),
                    },
                ),
                "sealed": base64.b64encode(blob).decode(),
            },
        )[0]
        == 200
    )
    w.start(SWINT_KEYS_SECRET_A="")  # the change is over
    assert w.keys()[0]["readable"] and w.opened(w.deliver("run-2")[1], "run-2")["key"] == KEY
    w.start(SWINT_KEYS_SECRET_A="33" * 32, SWINT_KEYS_SECRET_B="", SWINT_KEYS_SECRET_USE="A")
    # the volume without the service's key is worth nothing
    assert not w.keys()[0]["readable"] and "Replace it" in w.deliver("run-3")[1]["detail"]
    assert w.change("replace", key=KEY2)[0] == 200 and w.opened(w.deliver("run-4")[1], "run-4")["key"] == KEY2


def test_a_record_cannot_pass_for_another(w):
    w.change("add")
    w.change("add", id=K2, key=KEY2, runners=["other"])
    with sqlite3.connect(w.folder / "keys.db") as c:
        a = c.execute("select wrapped, kept from keys where id = ?", (K2,)).fetchone()
        c.execute("update keys set wrapped = ?, kept = ? where id = ?", (*a, K))
    w.cli("enroll", P, "lab", sealed.sha(w.machine))
    assert "cannot be opened" in w.deliver()[1]["detail"]


def test_what_it_needs_to_start(w):
    for k, v in (
        ("SWINT_KEYS_SECRET_A", "11"),
        ("SWINT_KEYS_SECRET_A", ""),
        ("SWINT_KEYS_SECRET_B", "11" * 32),
        ("SWINT_KEYS_SECRET_USE", "B"),
        ("SWINT_KEYS_SECRET_USE", "C"),
        ("SWINT_KEYS_TOKEN", "short"),
        ("SWINT_KEYS_PEOPLE", ""),
        ("SWINT_KEYS_PINS", "x"),
        ("SWINT_KEYS_PINS", ""),
    ):
        with pytest.raises((SystemExit, ValueError)):
            app({**w.env, k: v}, log=lambda x: None)
    with pytest.raises(SystemExit):
        w.cli("enroll", P, "lab", "0" * 10)


def test_the_limit_and_use_are_asked_again(w):
    w.change("add")
    w.at, w.answer = w.at + 700, {**w.answer, "used": 9}
    w.keys()
    end = time.monotonic() + 5
    while w.service.asking.locked() or w.keys()[0]["about"]["used"] != 9:
        assert time.monotonic() < end
        time.sleep(0.01)
    assert len(w.asked) == 2
