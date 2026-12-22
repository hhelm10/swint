import base64
import json
import subprocess
import sys
from pathlib import Path

import pytest

from swint.commands import (
    FROM_AGENT,
    FROM_CONSOLE,
    GIVEN,
    OPS,
    PREFIX,
    PUBLIC,
    Inbox,
    Rejected,
    key_id,
    open_envelope,
    parse_public,
    pin_of,
    _write,
    take,
    trusted_keys,
)

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey  # noqa: E402

NOW = 1_800_000_000_000
REQ = "01JFABCDEFGHJKMNPQRSTVWXYZ"
SHOWN = "a" * 64
VECTOR = json.loads((Path(__file__).parent / "vectors" / "command_v2.json").read_text())


def b64(b):
    return base64.b64encode(b).decode()


class Signer:
    def __init__(self, seed=b"\x01" * 32):
        self.ed, self.ml = Ed25519PrivateKey.from_private_bytes(seed), MLDSA65PrivateKey.from_seed_bytes(seed)
        self.public = self.ed.public_key().public_bytes_raw() + self.ml.public_key().public_bytes_raw()
        self.text, self.id = PUBLIC + b64(self.public), key_id(self.public)

    def sign(self, m):
        return {"ed25519": b64(self.ed.sign(m)), "ml-dsa-65": b64(self.ml.sign(m))}

    def __call__(self, n=0, raw=None, **kw):
        c = {
            "id": f"01JF{n:022d}",
            "project": "p1",
            "run": "r1",
            "op": "stop",
            "args": {},
            "by": "op",
            "reason": "",
            "issued": NOW + n,
            "expires": NOW + 60_000,
            **kw,
        }
        payload = json.dumps(c).encode() if raw is None else raw
        return {"v": 2, "key": self.id, "payload": b64(payload), "sigs": self.sign(PREFIX + payload)}


S = Signer()


@pytest.fixture
def box(tmp_path):
    return lambda **kw: Inbox(
        tmp_path / "r1", **{**dict(keys={S.id: S.public}, project="p1", run="r1", allow=OPS), **kw}
    )


def why(box, envelope, now=NOW):
    with pytest.raises(Rejected) as e:
        box.accept(envelope, now)
    return e.value.reason


def test_the_shared_example():
    public = parse_public(VECTOR["public"])
    assert open_envelope(VECTOR["envelope"], {key_id(public): public})["op"] == "message"


def test_only_pinned_keys_are_used():
    other = Signer(b"\x02" * 32)
    pin = pin_of(S.public)
    assert len(pin) == 81
    # the server offers the keys; a wrong, damaged or unknown one is never used
    half = PUBLIC + b64(S.public[:32] + other.public[32:])
    assert trusted_keys([pin], [other.text, half, "x", None, 5, S.text]) == {S.id: S.public}
    assert trusted_keys([pin], [other.text, half]) == {}
    for pins in ([], ["x"], [pin[:-1]], [pin.upper()], [pin, ""], [S.text]):
        with pytest.raises(ValueError):
            trusted_keys(pins, [S.text])


def test_accepts_and_hands_over_once(box, tmp_path):
    b = box()
    assert b.accept(S(1), NOW)["op"] == "stop"
    b.accept(S(2, op="message", args={"text": "hé\nllo"}), NOW)
    assert (tmp_path / "r1").stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in (tmp_path / "r1").rglob("*.json"))
    assert [c["args"]["text"] for c in take(tmp_path / "r1", ["message"], NOW)] == ["hé\nllo"]
    assert take(tmp_path / "r1", ["message"], NOW) == []
    assert [c["op"] for c in take(tmp_path / "r1", OPS, NOW)] == ["stop"]


def test_every_byte_is_covered(box):
    b, good = box(), S(1)
    payload = base64.b64decode(good["payload"])
    for i in range(0, len(payload), 7):
        bad = bytearray(payload)
        bad[i] ^= 1
        assert why(b, {**good, "payload": base64.b64encode(bytes(bad)).decode()}) == "bad signature"
    other = Signer(b"\x02" * 32)
    assert why(b, other(1)) == "unknown key" and why(b, {**other(1), "key": S.id}) == "bad signature"
    assert why(b, {**good, "sigs": S.sign(payload)}) == "bad signature"  # signed, but not as a command
    assert why(b, {**good, "sigs": S.sign(b"swint-command-v1\n" + payload)}) == "bad signature"
    for name in good["sigs"]:  # one right signature is not enough
        assert why(b, {**good, "sigs": {**good["sigs"], name: other(1)["sigs"][name]}}) == "bad signature"
    assert b.accept(good, NOW)


def test_refuses_what_is_not_for_here(box):
    b = box(allow=("stop", "pause", "resume", "deny"))
    assert why(b, S(1, project="p2")) == why(b, S(1, run="r2")) == "for another run"
    assert why(b, S(1, op="message", args={"text": "hi"})) == "not allowed here"
    assert why(b, S(1, op="exec", args={"cmd": "id"})) == "unknown operation"
    assert why(b, S(1), NOW + 60_000) == "expired" and why(b, S(1, issued=NOW + 120_001)) == "from the future"
    week = 7 * 24 * 3600 * 1000
    # as long as the API allows, and no longer
    assert why(b, S(2, issued=NOW - 10, expires=NOW - 10 + week + 1)) == "lasts more than 7 days"
    assert b.accept(S(3, issued=NOW - 10, expires=NOW - 10 + week), NOW)
    assert b.accept(S(1, run="*"), NOW)
    with pytest.raises(ValueError):
        box(allow=("stop", "exec"))


def test_replays_survive_a_restart_and_a_taken_command(box, tmp_path):
    box().accept(S(1), NOW)
    assert why(box(), S(1)) == "already used"
    take(tmp_path / "r1", OPS, NOW)
    assert why(box(), S(1)) == "already used"
    box().accept(S(5, expires=NOW + 120_000), NOW + 60_001)  # the old id is forgotten only once it has expired
    assert why(box(), S(1), NOW + 60_001) == "expired"


def test_a_crash_before_the_record_is_saved_does_not_reopen_it(box, monkeypatch):
    import swint.commands as m

    write = m._write
    monkeypatch.setattr(
        m, "_write", lambda p, v: write(p, v) if p.name != "seen.json" else (_ for _ in ()).throw(OSError("full"))
    )
    with pytest.raises(OSError):
        box().accept(S(1), NOW)
    monkeypatch.setattr(m, "_write", write)
    assert why(box(), S(1)) == "already used"


def test_a_damaged_record_is_not_ignored(box, tmp_path):
    box().accept(S(1), NOW)
    (tmp_path / "r1" / "seen.json").write_text("{")
    with pytest.raises(ValueError):
        box()


def test_late_commands_cannot_undo_newer_ones(box):
    b = box()
    b.accept(S(5, op="pause"), NOW)
    assert why(b, S(3, op="resume")) == why(b, S(6, op="resume", issued=NOW + 5)) == "older than the last one"
    b.accept(S(2, op="message", args={"text": "late but fine"}), NOW)
    b.accept(S(7, op="resume"), NOW)


def test_malformed(box):
    b = box()
    ok = S(1)
    for e in (
        None,
        [],
        "x",
        {},
        {**ok, "payload": 5},
        {**ok, "sigs": "!!"},
        {**ok, "sigs": None},
        {**ok, "sigs": {}},
        {**ok, "sigs": {"ed25519": ok["sigs"]["ed25519"]}},
        {**ok, "sigs": {**ok["sigs"], "rsa": ""}},
        {**ok, "sigs": {**ok["sigs"], "ml-dsa-65": "AAAA"}},
        {**ok, "sigs": {**ok["sigs"], "ed25519": 5}},
        {**ok, "payload": "é"},
        {**ok, "payload": "A" * 900_000},
    ):
        assert why(b, e) == "malformed"
    assert why(b, {**ok, "key": ["x"]}) == "unknown key"
    assert why(b, {**ok, "v": 1}) == why(b, {**ok, "v": 3}) == why(b, {**ok, "v": "2"}) == "unknown version"
    for raw in (b"", b"[]", b"\xff", b"{}", b"[" * 5000):
        assert why(b, S(raw=raw)) == "malformed"
    for kw in (
        {"id": "../../x"},
        {"id": 5},
        {"issued": True},
        {"expires": "soon"},
        {"expires": 1e300},
        {"args": []},
        {"args": {"x": 1}},
        {"run": None},
        {"op": "message"},
        {"op": "message", "args": {"text": ""}},
        {"op": "message", "args": {"text": " " * 0}},
        {"op": "approve", "args": {"request": REQ}},
        {"op": "approve", "args": {"request": REQ, "shown": "A" * 64}},
        {"op": "approve", "run": "*", "args": {"request": REQ, "shown": SHOWN}},
    ):
        assert why(b, S(2, **kw)) == "malformed", kw
    assert b.accept(S(3, op="approve", args={"request": REQ, "shown": SHOWN}), NOW)


def test_parallel_hooks_never_get_the_same_command(box, tmp_path, monkeypatch):
    b = box()
    for i in range(40):
        b.accept(S(i, op="message", args={"text": str(i)}), NOW)
    code = (
        f"from swint.commands import take\nfor c in take({str(tmp_path / 'r1')!r}, ['message'], {NOW}): "
        "print(c['args']['text'])"
    )
    root = Path(__file__).parents[1]
    ps = [subprocess.Popen([sys.executable, "-c", code], cwd=root, stdout=subprocess.PIPE, text=True) for _ in range(6)]
    got = [x for p in ps for x in p.communicate(timeout=60)[0].split()]
    assert all(p.returncode == 0 for p in ps) and sorted(map(int, got)) == list(range(40))


def test_messages_that_the_watch_pastes_are_not_for_the_hook(box, tmp_path):
    """In tmux the watch writes the operator's messages into the prompt, unless it gave one up to the hook, and those
    of other agents are still for the hook. Where the hook gives the operator's, it says that they come from the
    console, and the room it counts is for that too."""
    b, r1 = box(), tmp_path / "r1"
    b.accept(S(1, op="message", args={"text": "for the prompt"}), NOW)
    _write(
        r1 / "new" / "agent.json",
        {"id": "agent", "op": FROM_AGENT, "issued": NOW, "expires": NOW + 60_000, "name": "w", "args": {"text": "hi"}},
    )
    assert [c["op"] for c in take(r1, ["message", FROM_AGENT], NOW, pasted=["message"])] == [FROM_AGENT]
    (f,) = (r1 / "new").glob("*.json")
    _write(f, {**json.loads(f.read_text()), "hook": True})
    (c,) = take(r1, ["message", FROM_AGENT], NOW, pasted=["message"], label=True)
    assert c["given"] == FROM_CONSOLE + "for the prompt"
    for i in range(3):
        b.accept(S(10 + i, op="message", args={"text": "x" * (GIVEN // 2 - 20)}), NOW)
    assert len(take(r1, ["message"], NOW, label=True)) == 1  # two would fit without the line before each
    assert len(take(r1, ["message"], NOW)) == 2


def test_expired_while_waiting(box, tmp_path):
    box().accept(S(1), NOW)
    assert take(tmp_path / "r1", OPS, NOW + 60_000) == [] and not list((tmp_path / "r1" / "new").iterdir())


def test_public_key_text():
    for bad in (
        "",
        PUBLIC,
        PUBLIC + "AAAA",
        S.text[:-4],
        S.text.replace("v2", "v1"),
        "ed25519:" + b64(bytes(32)),
        PUBLIC + "!" * 2648,
    ):
        with pytest.raises(ValueError):
            parse_public(bad)


def test_a_watched_session_takes_only_plain_messages(tmp_path):
    """One that names an agent, or speaks as one, is for a launched run."""
    b = Inbox(tmp_path / "r9", {S.id: S.public}, "p1", "r1", ["message"])
    assert why(b, S(901, op="message", args={"to": {"agent": "a"}, "text": "x"})) == "malformed"
    assert why(b, S(902, op="inject", args={"from": "a", "to": "b", "text": "x"})) == "not allowed here"


def test_the_forms_of_args_that_the_api_checks_too():
    from swint.commands import form_ok

    d = json.loads((Path(__file__).parent / "vectors" / "args.json").read_text())
    key = lambda v: (
        {k: key(x) for k, x in v.items()} if isinstance(v, dict) else d["watch_key"] if v == "<watch key>" else v
    )  # noqa: E731
    assert len(d["cases"]) > 50
    for c in d["cases"]:
        assert form_ok(c["op"], key(c["args"]), c["run"]) is c["ok"], c


@pytest.mark.parametrize("n", [44_960, 44_975, 45_000, 45_100])
def test_the_label_fits_in_what_is_given(tmp_path, n):
    """45,000 emoji are 90,000 UTF-16 units, as much as GIVEN: with the operator's label before them, they go in two
    parts, and no text handed over is longer than GIVEN."""
    import time as clock

    from swint import commands

    (tmp_path / "new").mkdir()
    now = int(clock.time() * 1000)
    c = {"id": "01", "op": "message", "issued": now, "expires": now + 60_000, "args": {"text": "\U0001f600" * n}}
    (tmp_path / "new" / "01.json").write_text(json.dumps(c))
    given = []
    while list((tmp_path / "new").glob("*.json")):
        given += [x["given"] for x in commands.take(tmp_path, ["message"], label=True, one=True)]
    assert all(commands._units(g) <= commands.GIVEN for g in given)
    assert sum(g.count("\U0001f600") for g in given) == n
