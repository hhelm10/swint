"""Every example is accepted, and specs that are broken in one way each are refused."""

import copy
import importlib.util
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

HERE = Path(__file__).parent
_at = importlib.util.spec_from_file_location("swint_schema", HERE.parent / "client" / "swint" / "schema.py")
ours = importlib.util.module_from_spec(_at)  # by its file, so that this needs nothing installed
_at.loader.exec_module(ours)


def load(name):
    return json.loads((HERE / name).read_text())


def schema(name):
    Draft202012Validator.check_schema(load(name))
    return Draft202012Validator(load(name))


SWARM, TEMPLATE = schema("swarm.schema.json"), schema("template.schema.json")
SEARCH = load("examples/parallel-search.json")
TEMPLATES = sorted(p.name for p in HERE.glob("examples/*.template.json"))
SWARMS = sorted(p.name for p in HERE.glob("examples/*.json") if p.name not in TEMPLATES)


def wrong(validator, value):
    out = [f"{e.json_path}: {e.message[:200]}" for e in validator.iter_errors(value)]
    if validator is SWARM:  # the runner's own checker must agree, in every test here
        assert bool(out) == bool(ours.wrong(validator.schema, value)), (out, ours.wrong(validator.schema, value))
    return out


@pytest.mark.parametrize("name", SWARMS)
def test_example(name):
    e = load(f"examples/{name}")
    assert not wrong(SWARM, e)
    made = e.get("from", {}).get("template")
    if made and f"{made}.template.json" in TEMPLATES:  # its fields meet the template it names
        assert not wrong(Draft202012Validator(load(f"examples/{made}.template.json")["fields"]), e.get("fields", {}))


@pytest.mark.parametrize("name", TEMPLATES)
def test_template(name):
    t = load(f"examples/{name}")
    assert not wrong(TEMPLATE, t)
    Draft202012Validator.check_schema(t["fields"])
    assert not wrong(SWARM, {**t["swarm"], "spec": "swint.swarm/1", "id": "x", "name": "x"})


MODEL = {"model": {"provider": "openai", "id": "m", "connection": "openai"}}
JUDGE, DETECTOR = 0, 2  # their places in the example's plugins


def agent(e):
    return e["types"][0]


def plugin(e, i=DETECTOR):
    return e["plugins"][i]


def free(e, tick=None):
    e["schedule"] = {"mode": "free"}
    for p in e["plugins"]:
        p.pop("tick", None)
        if tick:
            p["tick"] = tick


GOOD = {
    "a model reviews": lambda e: e["gate"].update(reviewer=MODEL),
    "a person reviews": lambda e: e["gate"].update(reviewer="person"),
    "fixed rounds without a budget": lambda e: (e["schedule"].update(rounds=5), e.pop("budget")),
    "enforce with a command": lambda e: (e.update(gate={"mode": "enforce"}), plugin(e).update(applies="pause")),
    "enforce on an operation": lambda e: (e.update(gate={"mode": "enforce"}), plugin(e).update(holds="operation")),
    "a detector that only flags": lambda e: plugin(e).pop("holds"),
    "free, every five minutes": lambda e: free(e, {"minutes": 5}),
    "free, the manifest's own tick": free,
    "no plugins": lambda e: e.pop("plugins"),
    "the operator may cut it off": lambda e: agent(e).update(operator=["stop", "cut"]),
}
BAD = {
    "unknown key": lambda e: e.update(cutoff="x"),
    "a key's value as a variable": lambda e: agent(e).update(variables=["sk-abc"]),
    "a key in the model": lambda e: agent(e)["model"].update(api_key="x"),
    "no connection": lambda e: agent(e)["model"].pop("connection"),
    "cache-only without a recording": lambda e: e["runner"].pop("recording"),
    "live with a recording": lambda e: e["runner"].update(models="live"),
    "a dry run with models": lambda e: e.update(runner={"kind": "dry-run", "models": "live"}),
    "a pace for a run that is not dry": lambda e: e["runner"].update(dry_turn_seconds=1),
    "a pace that is too slow": lambda e: e.update(runner={"kind": "dry-run", "dry_turn_seconds": 11}),
    "one process without models": lambda e: e.update(runner={"kind": "one-process"}),
    "a preset with pairs": lambda e: e["topology"].update(preset="all"),
    "three in a pair": lambda e: e["topology"].update(flip=[["a", "b", "c"]]),
    "a path that leads out": lambda e: agent(e).update(files={"../x": "y"}),
    "an absolute path": lambda e: agent(e).update(files={"/etc/x": "y"}),
    "no agents of a type": lambda e: agent(e).update(n=0),
    "a pipe in an id": lambda e: agent(e).update(id="a|b"),
    "two scopes for one source": lambda e: agent(e)["grants"].update(library=["read", "write"]),
    "an unknown command": lambda e: agent(e).update(operator=["delete"]),
    "a plugin without inputs": lambda e: plugin(e).pop("inputs"),
    "a plugin without a kind": lambda e: plugin(e).pop("kind"),
    "may_hold, which holds replaced": lambda e: plugin(e).update(may_hold=True),
    "an unknown gate": lambda e: e["gate"].update(mode="off"),
    "a budget of nothing": lambda e: e["budget"].update(usd=0),
    "a line break in a name": lambda e: e.update(name="a\nb"),
    "rounds without an order": lambda e: e["schedule"].pop("order"),
    "endless: no rounds and no budget": lambda e: e.pop("budget"),
    "endless: an empty budget": lambda e: e.update(budget={}),
    "a tick by round when free": lambda e: free(e, {"every": "round"}),
    "two ticks": lambda e: plugin(e).update(tick={"minutes": 1, "outputs": 2}),
    "enforce without a command": lambda e: e.update(gate={"mode": "enforce"}),
    "a message applied without a reviewer": lambda e: plugin(e).update(applies="message"),
    "a detector that recommends cutting off": lambda e: plugin(e).update(recommends=["stop", "cut"]),
    "a detector that applies cutting off": lambda e: (
        e.update(gate={"mode": "enforce"}),
        plugin(e).update(applies="cut"),
    ),
    "a judge that holds": lambda e: plugin(e, JUDGE).update(holds="operation"),
    "a judge that does not say whom it tells": lambda e: plugin(e, JUDGE).pop("tells"),
    "a reviewer under enforce": lambda e: e.update(gate={"mode": "enforce", "reviewer": "person"}),
    "a reviewer by name": lambda e: e["gate"].update(reviewer="bob"),
    "the old list of detectors": lambda e: e.update(detectors=[]),
    "a nested setting": lambda e: plugin(e).update(settings={"a": {"b": 1}}),
}


@pytest.mark.parametrize("name", GOOD)
def test_accepted(name):
    e = copy.deepcopy(SEARCH)
    GOOD[name](e)
    assert not wrong(SWARM, e)


@pytest.mark.parametrize("name", BAD)
def test_refused(name):
    e = copy.deepcopy(SEARCH)
    BAD[name](e)
    assert wrong(SWARM, e)


def test_the_client_ships_this_schema():
    assert (HERE.parent / "client" / "swint" / "swarm.schema.json").read_bytes() == (
        HERE / "swarm.schema.json"
    ).read_bytes()
