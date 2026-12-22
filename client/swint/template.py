"""Swarm templates, as the runner uses them (docs/runner.md): check one, fill it in, and nothing else.

A launch brings only values. They are checked here against what the template and the runner's config leave open, with
the few JSON Schema keywords that takes, because the client has no dependencies. A keyword we don't know is refused,
never skipped."""

import copy
import json
import re
from datetime import date

ID = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
FIELD = re.compile(r"[a-z][a-z0-9_]{0,63}")
USE = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")
NOTES = {"title", "description", "default"}
PLAIN = {
    "string": {"minLength", "maxLength", "format", "enum", "const"},
    "integer": {"minimum", "maximum", "enum", "const"},
    "number": {"minimum", "maximum", "enum", "const"},
    "boolean": {"const"},
}
FIXED = {"spec", "id", "name", "from", "fields", "budget", "runner"}  # a launch sets these in other ways, or not at all
MAX_TEMPLATE = 512 * 1024


def is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e15


def _is(kind, v):
    return {
        "string": lambda: isinstance(v, str),
        "boolean": lambda: isinstance(v, bool),
        "number": lambda: is_number(v),
        "integer": lambda: is_number(v) and isinstance(v, int),
    }[kind]()


def same(a, b):
    """Equal as JSON: 1 is not true, and 1 is 1.0."""
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def _need(ok, why):
    if not ok:
        raise ValueError(why)


def _check_plain(s, where):
    kind = s.get("type")
    _need(
        isinstance(kind, str) and kind in PLAIN,
        f"{where}: its type must be one of {', '.join(PLAIN)}" + ("" if where.endswith("items") else " or array"),
    )
    odd = set(s) - PLAIN[kind] - NOTES - {"type"}
    _need(not odd, f"{where}: {sorted(odd)[0] if odd else ''} is not supported")
    for k in ("minLength", "maxLength"):
        _need(
            k not in s or (_is("integer", s[k]) and 0 <= s[k] <= 50_000),
            f"{where}: {k} must be a whole number up to 50000",
        )
    for k in ("minimum", "maximum"):
        _need(k not in s or is_number(s[k]), f"{where}: {k} must be a number")
    _need("format" not in s or s["format"] == "date", f"{where}: the only format is date")
    _need(
        "enum" not in s or (isinstance(s["enum"], list) and s["enum"] and all(_is(kind, v) for v in s["enum"])),
        f"{where}: enum must list values of its type",
    )
    _need("const" not in s or _is(kind, s["const"]), f"{where}: const must be of its type")
    if kind == "string":
        _need("maxLength" in s or "enum" in s or "const" in s or "format" in s, f"{where}: a text needs a maxLength")


def check_fields(schema):
    """Raises ValueError if the template asks for its fields in a way this runner cannot check."""
    _need(
        isinstance(schema, dict) and schema.get("type") == "object" and isinstance(schema.get("properties"), dict),
        "fields must be a schema of type object with properties",
    )
    odd = set(schema) - {"type", "properties", "required", "additionalProperties"} - NOTES
    _need(not odd, f"fields: {sorted(odd)[0] if odd else ''} is not supported")
    _need(schema.get("additionalProperties", False) is False, "fields: additionalProperties can only be false")
    props, required = schema["properties"], schema.get("required", [])
    _need(
        isinstance(required, list) and all(isinstance(r, str) and r in props for r in required),
        "fields: required names something that is not there",
    )
    for name, s in props.items():
        _need(FIELD.fullmatch(name) and isinstance(s, dict), f"field {name[:64]!r} has no usable name or schema")
        if s.get("type") == "array":
            odd = set(s) - {"type", "items", "maxItems"} - NOTES
            _need(not odd, f"field {name}: {sorted(odd)[0] if odd else ''} is not supported")
            _need(
                _is("integer", s.get("maxItems")) and 0 < s["maxItems"] <= 1000,
                f"field {name}: a list needs a maxItems up to 1000",
            )
            _need(isinstance(s.get("items"), dict), f"field {name}: a list needs items")
            _check_plain(s["items"], f"field {name}: items")
        else:
            _check_plain(s, f"field {name}")
        if "default" in s:
            check_value(s, s["default"], f"the default of {name}")


def check_value(s, v, where):
    if s["type"] == "array":
        _need(isinstance(v, list) and len(v) <= s["maxItems"], f"{where} must be a list of at most {s['maxItems']}")
        for x in v:
            check_value(s["items"], x, f"each of {where}")
        return
    _need(_is(s["type"], v), f"{where} must be of type {s['type']}")
    _need("enum" not in s or any(same(v, x) for x in s["enum"]), f"{where} is not one of the choices")
    _need("const" not in s or same(v, s["const"]), f"{where} is fixed")
    if isinstance(v, str):
        _need(s.get("minLength", 0) <= len(v) <= s.get("maxLength", 50_000), f"{where} is too short or too long")
        if s.get("format") == "date":
            try:
                _need(re.fullmatch(r"\d{4}-\d\d-\d\d", v, re.ASCII), "")
                date(*map(int, v.split("-")))
            except ValueError:
                raise ValueError(f"{where} must be a date, such as 2026-12-31") from None
    elif is_number(v):
        _need(s.get("minimum", v) <= v <= s.get("maximum", v), f"{where} is out of range")


def values(schema, given):
    """The fields, checked, with defaults for those left out."""
    _need(isinstance(given, dict), "the fields must be an object")
    odd = set(given) - set(schema["properties"])
    _need(not odd, f"the template has no field {sorted(odd)[0][:64] if odd else ''!r}")
    out = {}
    for name, s in schema["properties"].items():
        if name in given:
            check_value(s, given[name], f"field {name}")
            out[name] = given[name]
        elif "default" in s:
            out[name] = s["default"]
        else:
            _need(name not in schema.get("required", []), f"field {name} is missing")
    return out


def _text(v):
    return ", ".join(map(_text, v)) if isinstance(v, list) else v if isinstance(v, str) else json.dumps(v)


def fill(swarm, get):
    """Put values in the places the format has for them: {{name}} in tasks, prompts and files, {"$field": name} as a
    whole value of a ref or of settings. Every place is read once, so a value that looks like a place stays text."""
    swarm = copy.deepcopy(swarm)

    def text(t):
        return USE.sub(lambda m: _text(get(m[1])), t) if isinstance(t, str) else t

    def whole(d, k):
        if isinstance(d.get(k), dict):
            d[k] = {
                n: copy.deepcopy(get(v["$field"])) if isinstance(v, dict) and set(v) == {"$field"} else v
                for n, v in d[k].items()
            }

    agents = swarm.get("agents") or {}
    if "task" in swarm:
        swarm["task"] = text(swarm["task"])
    for t in [*_list(swarm, "types"), *(agents.values() if isinstance(agents, dict) else [])]:
        if isinstance(t, dict):
            for k in ("prompt", "task"):
                if k in t:
                    t[k] = text(t[k])
            if isinstance(t.get("files"), dict):
                t["files"] = {n: text(f) for n, f in t["files"].items()}
    for s in _list(swarm, "sources"):
        whole(s, "ref")
    for p in _list(swarm, "plugins"):
        whole(p, "settings")
    return swarm


def _list(o, k):
    v = o.get(k) or []
    _need(isinstance(v, list) and all(isinstance(x, dict) for x in v), f"{k} must be a list of objects")
    return v


def place(swarm, path):
    """(container, key) of a value such as types.researcher.n: a step into a list goes by id. It has to be there
    already."""
    here, steps = swarm, path.split(".")
    _need(steps[0] not in FIXED, f"{path} cannot be changed by a launch")
    for i, step in enumerate(steps):
        last = i == len(steps) - 1
        if isinstance(here, list):
            found = [x for x in here if isinstance(x, dict) and x.get("id") == step]
            _need(len(found) == 1 and not last, f"{path} is not in the template")
            here = found[0]
        else:
            _need(isinstance(here, dict) and step in here, f"{path} is not in the template")
            if last:
                return here, step
            here = here[step]


def check_rule(swarm, path, rule):
    """A rule of the config: {"min", "max"} for a number, or the list of values allowed."""
    box, key = place(swarm, path)
    if isinstance(rule, list):
        return _need(rule, f"change {path}: it allows nothing")
    _need(
        isinstance(rule, dict)
        and set(rule) == {"min", "max"}
        and all(is_number(v) for v in rule.values())
        and rule["min"] <= rule["max"],
        f"change {path}: give min and max, or a list of allowed values",
    )
    _need(is_number(box[key]), f"change {path}: min and max are for numbers")


def apply(swarm, rules, change):
    """Changes in place, each only as far as its rule goes."""
    _need(isinstance(change, dict), "the changes must be an object")
    for path, v in change.items():
        _need(path in rules, f"{path[:200]} cannot be changed here")
        box, key = place(swarm, path)
        rule = rules[path]
        if isinstance(rule, list):
            _need(
                any(type(v) is type(x) and v == x or is_number(v) and is_number(x) and v == x for x in rule),
                f"{path}: that value is not allowed here",
            )
        else:
            whole = isinstance(box[key], int)
            _need(
                is_number(v) and (not whole or isinstance(v, int)) and rule["min"] <= v <= rule["max"],
                f"{path} must be {'a whole number ' if whole else ''}from {rule['min']} to {rule['max']}",
            )
        box[key] = copy.deepcopy(v)


def load(raw):
    """A template from its bytes, with everything checked that can be before a launch."""
    _need(len(raw) <= MAX_TEMPLATE, "the template is larger than 512 KB")
    try:
        t = json.loads(raw.decode())
    except (ValueError, RecursionError):
        raise ValueError("the template is not JSON") from None
    _need(isinstance(t, dict) and t.get("template") == "swint.template/1", "it is not a swint.template/1")
    _need(
        set(t) <= {"template", "id", "version", "name", "about", "fields", "swarm"},
        "the template has parts this runner does not know",
    )
    _need(isinstance(t.get("id"), str) and len(t["id"]) <= 64 and ID.fullmatch(t["id"]), "the template needs an id")
    _need(
        all(isinstance(t.get(k), str) and 0 < len(t[k]) <= 200 and t[k].isprintable() for k in ("version", "name")),
        "the template needs a version and a name",
    )
    swarm = t.get("swarm")
    _need(
        isinstance(swarm, dict) and not set(swarm) & {"spec", "id", "name", "from"},
        "swarm must be an object without spec, id, name and from",
    )
    _need(swarm.get("runner") == {"kind": "none"}, 'its runner must be {"kind": "none"}: the launch decides')
    check_fields(t.get("fields"))

    def known(name):
        _need(
            isinstance(name, str) and name in t["fields"]["properties"],
            f"it uses a field that is not defined: {str(name)[:64]}",
        )
        return ""

    fill(swarm, known)
    return t


def build(t, rules, args, run):
    """The whole spec of a launch, made from the template. Only what `args` may set comes from outside."""
    given = values(t["fields"], args["fields"])

    def get(name):
        _need(name in given, f"field {name} is missing")
        return given[name]

    swarm = copy.deepcopy(t["swarm"])
    apply(swarm, rules, args["change"])  # first, so that no value of a field is taken for a part of the template
    swarm = fill(swarm, get)
    live = args["mode"] == "live"
    return {
        "spec": "swint.swarm/1",
        "id": re.sub(r"[^a-z0-9]+", "-", run.lower()).strip("-")[:64].strip("-"),
        "name": args["name"],
        "from": {"template": t["id"], "version": t["version"]},
        **({"fields": given} if given else {}),
        **swarm,
        "budget": {**({"usd": args["usd"]} if live else {}), "minutes": args["minutes"]},
        "runner": {"kind": "one-process", "models": "live"} if live else {"kind": "dry-run"},
    }
