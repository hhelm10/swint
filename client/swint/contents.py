"""An agent's conversation in the format of Google's generateContent. `swint.swarm` keeps it in the older chat format,
and beside it the parts that came from Google.

swint doesn't count on Google to remember anything, so each call sends the whole conversation. A part can carry a thought signature, which
stands for the model's reasoning. Google refuses a call of a tool that comes back without its signature, so every part
goes back unchanged."""

import json
import re

from .messages import NOT_DONE

KIND = "generate"  # what the gateway calls this format
# the last models that use a temperature. Later ones ignore it without saying so
WARM = re.compile(r"gemini-(1|2|3-|3\.1)")
OLD = re.compile(r"gemini-[12]")  # these have a budget for thinking in place of a level
LOW_TO_HIGH = ("low", "medium", "high")
LEVELS = (  # as Google's page on thinking said on 2026-12-19. Any other model takes up to xhigh
    (re.compile(r"gemini-3-pro"), ("low", "high")),
    (re.compile(r"gemini-(3|4-carbon)"), LOW_TO_HIGH),
)
DECLINED = ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "ESCALATION")
CUT = ("MAX_TOKENS", "CONTINUATION")


def levels(id):
    """The efforts that a model takes."""
    if OLD.match(id):
        return ()
    return next((some for which, some in LEVELS if which.match(id)), (*LOW_TO_HIGH, "xhigh"))


def cannot(m):
    """What these settings of a model ask for that it does not take, or None."""
    conf, id = m.get("settings") or {}, m["id"]
    effort, some = conf.get("effort"), levels(id)
    if m.get("route"):
        return "a route is only for openrouter"
    if conf.get("temperature") is not None and not WARM.match(id):
        return f"{id} takes no temperature"
    if effort and not some:
        return f"{id} takes no effort"
    if effort and effort not in some:
        return f"{id} takes no effort of {effort}, only {', '.join(some)}"
    return None


def path(m):
    return f"v1beta/models/{m['id']}:generateContent"


def limited(body, tokens):
    """The request with a limit of tokens for its answer."""
    return {**body, "generationConfig": {**body["generationConfig"], "maxOutputTokens": tokens}}


def _calls(parts):
    """[(id, call)] of an answer. Earlier models give their calls no id, so those are counted."""
    calls = [p["functionCall"] for p in parts if "functionCall" in p]
    return [(c.get("id") or f"call-{i}", c) for i, c in enumerate(calls)]


def _result(id, call, text):
    own = {"id": call["id"]} if call.get("id") else {}
    return {"functionResponse": {**own, "name": call["name"], "response": {"result": text}}}


def asked(history):
    """The contents of a conversation, without what the agent is told at the start. Results of tools come first in a
    turn of the user."""
    out, calls, results = [], [], {}

    def user(*parts):
        if not out or out[-1]["role"] != "user":
            out.append({"role": "user", "parts": []})
        out[-1]["parts"] += parts

    def rest():
        """A result for every call, as Google expects as many results as calls."""
        if calls:
            user(*(_result(id, c, results.get(id, NOT_DONE)) for id, c in calls))
        calls.clear()
        results.clear()

    for m in history[1:]:
        if m["role"] == "tool":
            results[m["tool_call_id"]] = m["content"]
            continue
        rest()
        if m["role"] == "user":
            user({"text": m["content"]})
            continue
        parts = m.get("blocks") or [{"text": m["content"]}]
        out.append({"role": "model", "parts": parts})
        calls += _calls(parts)
    rest()
    return out


def _tool(t):
    f = t["function"]
    return {"name": f["name"], "description": f["description"], "parametersJsonSchema": f["parameters"]}


def body(m, conf, history, tools, every):
    """A request without its limit of tokens. `every`: all tools this agent ever has, `tools`: those it may use now."""
    config = {k: conf[k] for k in ("temperature", "seed") if conf.get(k) is not None}
    if conf.get("effort") and not OLD.match(m["id"]):
        config["thinkingConfig"] = {"thinkingLevel": conf["effort"]}
    out = {
        "systemInstruction": {"parts": [{"text": history[0]["content"]}]},
        "contents": asked(history),
        "generationConfig": config,
    }
    if every:
        out["tools"] = [{"functionDeclarations": [_tool(t) for t in every]}]
        if not tools:
            out["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}
    return out


def answered(d):
    """An answer in the chat format, with its parts as `blocks`. Raises ValueError, KeyError or TypeError if it is
    none."""
    declined = {"role": "assistant", "content": None, "declined": True}
    if not d.get("candidates"):
        if (d.get("promptFeedback") or {}).get("blockReason"):
            return declined
        raise ValueError
    first = d["candidates"][0]
    why, parts = first["finishReason"], (first.get("content") or {}).get("parts") or []
    if why in DECLINED:  # the provider stopped the answer, so the part that came is not used
        return declined
    if not isinstance(parts, list) or not all(isinstance(p, dict) for p in parts):
        raise ValueError
    if why in CUT and parts and "functionCall" in parts[-1]:  # a call of a tool that was cut off is left out
        parts = parts[:-1]
    elif why not in CUT and why != "STOP":  # such as a call that Google could not read: only text counts
        parts = [p for p in parts if "functionCall" not in p]
    text = "".join(p["text"] for p in parts if isinstance(p.get("text"), str) and not p.get("thought"))
    wants = [
        {"id": id, "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c.get("args") or {})}}
        for id, c in _calls(parts)
    ]
    return {
        "role": "assistant",
        "content": text or None,
        **({"tool_calls": wants} if wants else {}),
        **({"blocks": parts} if parts else {}),
    }
