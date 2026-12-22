"""An agent's conversation in the format of OpenAI's Responses API. `swint.swarm` keeps it in the older chat format,
and beside it the output items that came from OpenAI.

Nothing is stored at OpenAI, so each call sends the whole conversation. The reasoning comes back encrypted, and has to
be returned unchanged and in its place. Their newer models drop reasoning when anything before it has changed, so a
conversation only grows, and the tools are the same in every call of an agent."""

import re

from .messages import NOT_DONE

KIND = "responses"  # what the gateway calls this format
DAY = r"(-\d{4}-\d\d-\d\d)?"
OLD = re.compile(r"gpt-[34]")  # models that don't reason: they take a temperature and no effort
EFFORTS = (  # as the page of each model said on 2026-12-19. Any other takes what OpenAI lets it
    (re.compile(rf"gpt-5(\.1)?{DAY}"), ("low", "medium", "high")),
    (re.compile(rf"gpt-5\.[245](-mini|-nano)?{DAY}"), ("low", "medium", "high", "xhigh")),
)


def cannot(m):
    """What these settings of a model ask for that it does not take, or None."""
    conf, id = m.get("settings") or {}, m["id"]
    if m.get("route"):
        return "a route is only for openrouter"
    if conf.get("seed") is not None:
        return "models of openai take no seed"
    if conf.get("temperature") is not None and not OLD.match(id):
        return f"{id} takes no temperature"
    effort = conf.get("effort")
    if effort and OLD.match(id):
        return f"{id} takes no effort"
    for which, levels in EFFORTS:
        if effort and which.fullmatch(id) and effort not in levels:
            return f"{id} takes no effort of {effort}, only {', '.join(levels)}"
    return None


def path(m):
    return "v1/responses"


def limited(body, tokens):
    """The request with a limit of tokens for its answer."""
    return {**body, "max_output_tokens": tokens}


def asked(history):
    """The input items of a conversation. What an agent is told at the start is its first message, so that it stays in
    front."""
    out, calls, results = [{"role": "developer", "content": history[0]["content"]}], [], {}

    def rest():
        """A result for every call, as the API refuses a conversation without it."""
        out.extend({"type": "function_call_output", "call_id": id, "output": results.get(id, NOT_DONE)} for id in calls)
        calls.clear()
        results.clear()

    for m in history[1:]:
        if m["role"] == "tool":
            results[m["tool_call_id"]] = m["content"]
            continue
        rest()
        if m.get("blocks"):
            out += m["blocks"]
            calls += [x["call_id"] for x in m["blocks"] if x["type"] == "function_call"]
        else:
            out.append({"role": m["role"], "content": m["content"]})
    rest()
    return out


def body(m, conf, history, tools, every):
    """A request without its limit of tokens. `every`: all tools this agent ever has, `tools`: those it may use now."""
    out = {"model": m["id"], "input": asked(history), "store": False}
    # OpenAI adds this by itself when nothing is stored. Asked for all the same: without it no turn could go on
    if not OLD.match(m["id"]):
        out["include"] = ["reasoning.encrypted_content"]
    if conf.get("effort") and not OLD.match(m["id"]):
        out["reasoning"] = {"effort": conf["effort"]}
    if conf.get("temperature") is not None:
        out["temperature"] = conf["temperature"]
    if every:
        out["tools"] = [{"type": "function", "strict": False, **t["function"]} for t in every]
        if not tools:
            out["tool_choice"] = "none"
    return out


def _kept(items):
    """The items of an answer that was cut off, without half a call, and without reasoning that nothing follows."""
    kept = [x for x in items if x["type"] != "function_call" or x.get("status") == "completed"]
    while kept and kept[-1]["type"] == "reasoning":
        kept.pop()
    return kept


def _text(items):
    parts = [p for x in items if x["type"] == "message" for p in x["content"]]
    return "".join(
        p["text"] if p["type"] == "output_text" else p["refusal"]
        for p in parts
        if p["type"] in ("output_text", "refusal")
    )


def answered(d):
    """An answer in the chat format, with its items as `blocks`. Raises ValueError, KeyError or TypeError if it is
    none."""
    items, status = d.get("output"), d.get("status")
    if status not in ("completed", "incomplete") or not isinstance(items, list):
        raise ValueError
    if not all(isinstance(x, dict) and isinstance(x.get("type"), str) for x in items):
        raise ValueError
    if status == "incomplete":
        # the provider stopped the answer, so the part that came is not used
        if (d.get("incomplete_details") or {}).get("reason") == "content_filter":
            return {"role": "assistant", "content": None, "declined": True}
        items = _kept(items)
    wants = [
        {"id": x["call_id"], "type": "function", "function": {"name": x["name"], "arguments": x["arguments"]}}
        for x in items
        if x["type"] == "function_call"
    ]
    return {
        "role": "assistant",
        "content": _text(items) or None,
        **({"tool_calls": wants} if wants else {}),
        **({"blocks": items} if items else {}),
    }
