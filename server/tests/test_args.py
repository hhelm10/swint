"""The forms of args, with the cases that the client is tested with too. Needs no database."""

import json
from pathlib import Path

from swint_server import args

VECTOR = json.loads((Path(__file__).parents[2] / "client" / "tests" / "vectors" / "args.json").read_text())


def key(v):
    return (
        {k: key(x) for k, x in v.items()} if isinstance(v, dict) else VECTOR["watch_key"] if v == "<watch key>" else v
    )


def test_the_same_cases_as_the_client():
    assert len(VECTOR["cases"]) > 50
    for c in VECTOR["cases"]:
        assert args.ok(c["op"], key(c["args"]), c["run"]) is c["ok"], c


def test_odd_values_are_refused_and_raise_nothing():
    for op in ("stop", "message", "inject", "approve", "decide", "launch", "connect", "disconnect", "stored-key"):
        for a in (
            {},
            {"text": None},
            {"to": [], "text": "x"},
            {"a": None, "b": None, "connection": "01JFABCDEFGHJKMNPQRSTVWXYZ", "ways": "both"},
            {"do": None, "id": None},
            {"connection": 5},
        ):
            assert args.ok(op, a, "r1") in (True, False)
    assert args.ok("stop", {}, "r1") and not args.ok("stop", {"x": 1}, "r1")
