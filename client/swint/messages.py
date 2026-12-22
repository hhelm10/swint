"""An agent's conversation in the format of Anthropic's Messages API. `swint.swarm` keeps it in the OpenAI format, and
beside it the blocks that came from Anthropic.

Their models check that what came before a thinking block is still the same: the system prompt, the tools and every
earlier message. So the blocks go back exactly as they came, nothing that was sent once is changed later, and the tools
are the same in every call of an agent."""

import json
import re

KIND = "messages"  # what the gateway calls this format
NO_EFFORT = re.compile(r"claude-(haiku|sonnet)-4-5")  # these take no effort
NOT_DONE = "Not done: too many calls in one answer."


def cannot(m):
    """What these settings of a model ask for that the API has not, or None."""
    conf = m.get("settings") or {}
    for k in ("temperature", "seed"):
        if conf.get(k) is not None:
            return f"models of anthropic take no {k}"
    if conf.get("effort") and NO_EFFORT.match(m["id"]):
        return f"{m['id']} takes no effort"
    return "a route is only for openrouter" if m.get("route") else None


def path(m):
    return "v1/messages"


def limited(body, tokens):
    """The request with a limit of tokens for its answer."""
    return {**body, "max_tokens": tokens}


def asked(history):
    """(the system prompt, the messages) of a conversation. The results of tools and the text after them are one message
    of the user."""
    out, system = [], history[0]["content"]

    def user(*blocks):
        if not out or out[-1]["role"] != "user":
            out.append({"role": "user", "content": []})
        out[-1]["content"] += blocks

    def rest():
        """A result for every call that has none, as the API refuses a conversation without it."""
        if out and out[-1]["role"] == "assistant":
            user(*({"type": "tool_result", "tool_use_id": id, "content": results.get(id, NOT_DONE)} for id in calls))
            calls.clear()

    calls, results = [], {}
    for m in history[1:]:
        if m["role"] == "tool":
            results[m["tool_call_id"]] = m["content"]
            continue
        if calls:
            rest()
            results = {}
        if m["role"] == "user":
            user({"type": "text", "text": m["content"]})
            continue
        blocks = m.get("blocks") or [{"type": "text", "text": m["content"]}]
        out.append({"role": "assistant", "content": blocks})
        calls = [b["id"] for b in blocks if b.get("type") == "tool_use"]
    if calls:
        rest()
    return system, out


def body(m, conf, history, tools, every):
    """A request without its max_tokens. `every`: all tools this agent ever has. In a call that may use fewer, it is
    told so in other ways: none at all here, or by the answer to a call."""
    system, messages = asked(history)
    out = {"model": m["id"], "system": system, "messages": messages}
    if conf.get("effort") and not NO_EFFORT.match(m["id"]):
        out["output_config"] = {"effort": conf["effort"]}
    if every:
        out["tools"] = [
            {
                "name": t["function"]["name"],
                "description": t["function"]["description"],
                "input_schema": t["function"]["parameters"],
            }
            for t in every
        ]
        if not tools:
            out["tool_choice"] = {"type": "none"}
    return out


def answered(d):
    """An answer in the OpenAI format, with its `blocks`. Raises ValueError if it is none."""
    blocks, why = d.get("content"), d.get("stop_reason")
    if (
        not isinstance(blocks, list)
        or not all(isinstance(b, dict) and isinstance(b.get("type"), str) for b in blocks)
        or not isinstance(why, str)
    ):
        raise ValueError
    if why == "refusal":  # the provider stopped the answer, so the part that came is not used
        return {"role": "assistant", "content": None, "declined": True}
    calls = [b for b in blocks if b["type"] == "tool_use"]
    text = "".join(b["text"] for b in blocks if b["type"] == "text" and isinstance(b.get("text"), str))
    part = why in ("max_tokens", "model_context_window_exceeded") and blocks and blocks[-1]["type"] == "tool_use"
    # a call of a tool that was cut off is left out
    wants = [
        {
            "id": b["id"],
            "type": "function",
            "function": {"name": b["name"], "arguments": "" if part and b is blocks[-1] else json.dumps(b["input"])},
        }
        for b in calls
    ]
    kept = [b for b in blocks if b["type"] != "text" or b.get("text")]
    return {
        "role": "assistant",
        "content": text or None,
        **({"tool_calls": wants} if wants else {}),
        **({"blocks": kept} if kept else {}),
    }
