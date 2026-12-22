"""Checks a value against a JSON Schema, with the keywords that swarm.schema.json uses: the client has no dependencies.
A keyword it does not know is an error, never skipped. `spec/test_spec.py` compares it with the jsonschema package."""

import json
import re

NOTES = {"$schema", "$comment", "$defs", "title", "description"}
KNOWN = NOTES | {
    "$ref",
    "type",
    "const",
    "enum",
    "properties",
    "required",
    "additionalProperties",
    "propertyNames",
    "minProperties",
    "maxProperties",
    "dependentRequired",
    "items",
    "minItems",
    "maxItems",
    "uniqueItems",
    "pattern",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "oneOf",
    "anyOf",
    "allOf",
    "not",
    "if",
    "then",
    "else",
}


def number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


KIND = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
    "number": number,
    "integer": lambda v: number(v) and v == v and abs(v) != float("inf") and int(v) == v,
}


def same(a, b):
    """Equal as JSON: 1 is 1.0, and true is not 1."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(same, a, b))
    return a == b


def wrong(schema, v, at="it", root=None):
    """The first thing that is wrong, in words, or None. It names places and rules, and repeats no more than a short
    name from the value."""
    root = schema if root is None else root
    if schema is True:
        return None
    if schema is False:
        return f"{at} may not be there"
    if set(schema) - KNOWN:
        raise NotImplementedError(f"this schema uses {sorted(set(schema) - KNOWN)[0]}")
    go = lambda s, x=v, where=at: wrong(s, x, where, root)
    if "$ref" in schema:
        here = root
        for step in schema["$ref"].split("/")[1:]:
            here = here[step]
        bad = go(here)
        if bad:
            return bad
    kinds = schema.get("type")
    if kinds and not any(KIND[k](v) for k in ([kinds] if isinstance(kinds, str) else kinds)):
        return f"{at} must be {kinds if isinstance(kinds, str) else ' or '.join(kinds)}"
    if "const" in schema and not same(schema["const"], v):
        return f"{at} must be {json.dumps(schema['const'])}"
    if "enum" in schema and not any(same(x, v) for x in schema["enum"]):
        return f"{at} must be one of {', '.join(map(json.dumps, schema['enum']))}"
    bad = None
    if isinstance(v, dict):
        bad = _object(schema, v, at, go)
    elif isinstance(v, list):
        bad = _array(schema, v, at, go)
    elif isinstance(v, str):
        if not schema.get("minLength", 0) <= len(v) <= schema.get("maxLength", len(v)):
            bad = f"{at} is too long or too short"
        elif "pattern" in schema and not re.search(re.sub(r"(?<!\\)\$$", r"\\Z", schema["pattern"]), v):
            bad = f"{at} has a form that is not allowed"
    elif number(v) and (
        not schema.get("minimum", v) <= v <= schema.get("maximum", v)
        or not v > schema.get("exclusiveMinimum", float("-inf"))
    ):
        bad = f"{at} is out of range"
    if bad:
        return bad
    for s in schema.get("allOf", ()):
        bad = go(s)
        if bad:
            return bad
    for word, right in (("anyOf", lambda n: n > 0), ("oneOf", lambda n: n == 1)):
        if word in schema:
            each = [go(s) for s in schema[word]]
            if not right(sum(x is None for x in each)):
                return next((x for x in each if x and not x.startswith(f"{at} must be")), None) or next(
                    (x for x in each if x), f"{at} fits more than one form"
                )
    if "not" in schema and go(schema["not"]) is None:
        return f"{at} has a form that is not allowed"
    if "if" in schema:
        return go(schema.get("then" if go(schema["if"]) is None else "else", True))
    return None


def _object(schema, v, at, go):
    known, more, names = (
        schema.get("properties", {}),
        schema.get("additionalProperties", True),
        schema.get("propertyNames"),
    )
    for k in schema.get("required", ()):
        if k not in v:
            return f"{at} needs {k}"
    for k, also in schema.get("dependentRequired", {}).items():
        if k in v and not set(also) <= set(v):
            return f"{at} needs {', '.join(also)} with {k}"
    if not schema.get("minProperties", 0) <= len(v) <= schema.get("maxProperties", len(v)):
        return f"{at} has too many or too few entries"
    for k, x in v.items():
        name = f"{at}.{k[:64]}" if at != "it" else k[:64]
        if names is not None and go(names, k, name):
            return f"{name} is not an allowed name"
        if k not in known and more is False:
            return f"{name} is not known"
        bad = go(known.get(k, more), x, name)
        if bad:
            return bad
    return None


def _array(schema, v, at, go):
    if not schema.get("minItems", 0) <= len(v) <= schema.get("maxItems", len(v)):
        return f"{at} has too many or too few entries"
    if schema.get("uniqueItems") and any(same(x, y) for i, x in enumerate(v) for y in v[:i]):
        return f"{at} has an entry twice"
    for i, x in enumerate(v):
        bad = go(schema.get("items", True), x, f"{at}[{i}]")
        if bad:
            return bad
    return None
