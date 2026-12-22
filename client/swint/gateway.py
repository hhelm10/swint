"""The model gateway of a run (docs/gateway.md): `swint runner` starts one for each live run, on localhost. It
alone has the model keys. It lets a call through only if the most it can cost still fits under the cap, and books what
it did cost.

It speaks the part of the OpenAI formats, and of Anthropic's and Google's, that it can put a price on. Whatever else a
request asks for is refused by name."""

import hmac
import json
import os
import re
import secrets
import select
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import client, swarm
from .redact import redact_text

PROVIDERS = {
    "openrouter": "https://openrouter.ai/api/v1",
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "google": "https://generativelanguage.googleapis.com/v1beta",
}
# the variable that holds the key of each, unless runner.json names another
KEYS = {
    "openrouter": "OPENROUTER_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GEMINI_API_KEY",
}
AT_ONCE, WAIT = 64, 300  # calls at the same time; seconds without a byte from either side
MAX_BODY, MAX_ANSWER = 20 * 1024 * 1024, 64 * 1024 * 1024
AGENT = re.compile(r"[\x21-\x7e]{1,128}")
BOTH = {"model", "user", "provider", "usage"}
CHAT = BOTH | {
    "messages",
    "max_tokens",
    "max_completion_tokens",
    "stream",
    "stream_options",
    "temperature",
    "top_p",
    "top_k",
    "top_a",
    "min_p",
    "frequency_penalty",
    "presence_penalty",
    "repetition_penalty",
    "seed",
    "stop",
    "n",
    "logprobs",
    "top_logprobs",
    "logit_bias",
    "response_format",
    "structured_outputs",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "reasoning",
    "reasoning_effort",
    "include_reasoning",
    "verbosity",
}
EMBED = BOTH | {"input", "dimensions", "encoding_format"}
# max_price is replaced
ROUTING = {
    "order",
    "only",
    "ignore",
    "allow_fallbacks",
    "require_parameters",
    "data_collection",
    "zdr",
    "sort",
    "quantizations",
    "max_price",
}
VERSIONS = ("2026-10-21", "2023-06-01")  # of Anthropic's API, the first for a program that names none
MESSAGES = {
    "model",
    "messages",
    "system",
    "max_tokens",
    "stream",
    "stop_sequences",
    "temperature",
    "top_p",
    "top_k",
    "thinking",
    "tools",
    "tool_choice",
    "metadata",
    "cache_control",
    "output_config",
    "service_tier",
}
TOOL = {
    "type",
    "name",
    "description",
    "input_schema",
    "strict",
    "input_examples",
    "eager_input_streaming",
    "cache_control",
}
BLOCKS = ("text", "thinking", "redacted_thinking", "tool_use", "tool_result")
# what one region only can cost more, as a workspace can be set to; tokens that tools or an output format can add unseen
# (800 are documented)
REGION, UNSEEN = 1.1, 1000
# times the price for input that newer models of OpenAI and Google write to their cache, which they do by themselves
WRITE = 1.25
RESPONSES = {
    "model",
    "input",
    "instructions",
    "max_output_tokens",
    "stream",
    "stream_options",
    "temperature",
    "top_p",
    "top_logprobs",
    "reasoning",
    "text",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "metadata",
    "user",
    "safety_identifier",
    "prompt_cache_key",
    "prompt_cache_options",
    "truncation",
    "include",
    "store",
    "service_tier",
}
FUNCTION = {"type", "name", "description", "parameters", "strict"}
ITEMS = ("message", "reasoning", "function_call", "function_call_output")
GENERATE = {
    "contents",
    "systemInstruction",
    "tools",
    "toolConfig",
    "safetySettings",
    "generationConfig",
    "cacheControl",
    "serviceTier",
    "store",
}
CONFIG = {
    "temperature",
    "topP",
    "topK",
    "maxOutputTokens",
    "stopSequences",
    "candidateCount",
    "seed",
    "presencePenalty",
    "frequencyPenalty",
    "responseMimeType",
    "responseSchema",
    "responseJsonSchema",
    "_responseJsonSchema",
    "responseLogprobs",
    "logprobs",
    "thinkingConfig",
    "responseModalities",
}
PART, REPLY = {"text", "thought", "thoughtSignature", "functionCall", "functionResponse"}, {"id", "name", "response"}
# from this day Google charges for what Gemini 4 writes to its cache, without saying how much that was
WRITES = "2027-01-12"
SAID = {
    "role",
    "content",
    "name",
    "tool_calls",
    "tool_call_id",
    "refusal",
    "reasoning",
    "reasoning_content",
    "reasoning_details",
}


class Refused(Exception):
    def __init__(self, status, code, why):
        super().__init__(why)
        self.status, self.code = status, code


def _need(ok, why, status=400, code="not_possible"):
    if not ok:
        raise Refused(status, code, why)


def _whole(v, least=1):
    return isinstance(v, int) and not isinstance(v, bool) and v >= least


def _known(d, keys, what):
    _need(isinstance(d, dict), f"{what} must be an object")
    odd = sorted(set(d) - keys)
    _need(not odd, f"the gateway does not pass on {what} with {redact_text(', '.join(odd))[:200]}")


def checked(kind, provider, d, price, room):
    """What to send on for this request, and the most tokens it can make, for the OpenAI format. It may make `room` if
    it sets no limit. Raises Refused for anything that could cost something the gateway cannot count."""
    _known(d, CHAT if kind == "chat" else EMBED, "a request")
    if provider == "openrouter":
        routing = d.get("provider") or {}
        _known(routing, ROUTING, "`provider`")
        price = {**price, **(price.get("long") or {})}
        d = {
            **d,
            "provider": {
                **routing,
                "max_price": {"prompt": price["input"], "completion": price["output"], "request": 0},
            },
        }
    else:
        _need("provider" not in d, "`provider` is only for openrouter")
    d.pop("usage", None)  # asks OpenRouter for what it always sends
    if kind != "chat":
        return d, 0
    _need(price["output"], "this model is listed without a price for output, so only for embeddings", 403, "model")
    _need(isinstance(d.get("messages"), list) and d["messages"], "`messages` must be a list")
    for m in d["messages"]:
        _known(m, SAID, "a message")
        parts = m.get("content")
        _need(parts is None or isinstance(parts, (str, list)), "the content of a message must be text")
        for p in parts if isinstance(parts, list) else ():
            _need(
                isinstance(p, dict) and p.get("type") in ("text", "refusal"),
                "the gateway passes on text only, no pictures, sound or files",
            )
    tools = d.get("tools")
    _need(
        tools is None
        or isinstance(tools, list)
        and all(isinstance(t, dict) and t.get("type") == "function" for t in tools),
        "only tools of type `function` are possible, not those a provider runs",
    )
    _need(d.get("stream") is None or isinstance(d["stream"], bool), "`stream` must be true or false")
    limits = [d[k] for k in ("max_tokens", "max_completion_tokens") if d.get(k) is not None]
    n = 1 if d.get("n") is None else d["n"]
    _need(all(map(_whole, limits)) and _whole(n), "`max_tokens` and `n` must be whole numbers from 1")
    if not limits:
        limits = [room]
        d["max_completion_tokens" if provider == "openai" else "max_tokens"] = room
    if provider == "openai":  # a project can be set to a dearer tier
        d["service_tier"] = "default"
    if provider == "openai" and d.get("stream"):  # without it OpenAI says nothing about the tokens of a stream
        options = d.get("stream_options") or {}
        _need(isinstance(options, dict), "`stream_options` must be an object")
        d["stream_options"] = {**options, "include_usage": True}
    return d, max(limits) * n


def writing(provider, model):
    """How many times the price for input it can cost that a model of OpenAI or Google writes to its cache by itself."""
    if provider == "google":
        return (
            WRITE
            if time.strftime("%Y-%m-%d", time.gmtime()) >= WRITES and not re.match(r"gemini-[123][.-]", model)
            else 1
        )
    return WRITE if provider == "openai" else 1


def dearest(provider, model):
    """How many times the listed prices for input and for output a call can cost."""
    return (REGION, REGION) if provider == "anthropic" else (writing(provider, model), 1)


def headers_for(provider, key, version=None):
    return (
        {"x-api-key": key, "anthropic-version": version or VERSIONS[0]}
        if provider == "anthropic"
        else {"x-goog-api-key": key}
        if provider == "google"
        else {"Authorization": f"Bearer {key}"}
    )


def at(price, length):
    """The prices for a prompt of so many tokens, as some models cost more for a long one. `cache_read` is what the
    owner listed, or None."""
    long = price.get("long")
    p = long if long and length > long["over"] else price
    return p["input"], p["output"], p.get("cache_read")


def _blocks(content, kinds):
    _need(isinstance(content, (str, list)), "content must be text or a list of blocks")
    for b in content if isinstance(content, list) else ():
        _need(
            isinstance(b, dict) and b.get("type") in kinds,
            "the gateway passes on text, thinking and calls of the program's own tools only, no pictures or files",
        )
        if b["type"] == "tool_result" and b.get("content") is not None:
            _blocks(b["content"], ("text",))


def checked_messages(d, room):
    """The same for Anthropic's Messages API: what to send on, and the most tokens it can make."""
    _known(d, MESSAGES, "a request")
    _need(isinstance(d.get("messages"), list) and d["messages"], "`messages` must be a list")
    for m in d["messages"]:
        _known(m, {"role", "content"}, "a message")
        _blocks(m.get("content"), BLOCKS)
    if d.get("system") is not None:
        _blocks(d["system"], ("text",))
    _need(d.get("tools") is None or isinstance(d["tools"], list), "`tools` must be a list")
    for t in d.get("tools") or ():
        _need(
            isinstance(t, dict) and t.get("type") in (None, "custom"),
            "only the program's own tools are possible, not those that Anthropic defines or runs",
        )
        _known(t, TOOL, "a tool")
    if d.get("output_config") is not None:
        _known(d["output_config"], {"effort", "format"}, "`output_config`")
    _need(d.get("stream") is None or isinstance(d["stream"], bool), "`stream` must be true or false")
    _need(d.get("service_tier") in (None, "standard_only"), "only the standard service tier is possible")
    out = room if d.get("max_tokens") is None else d["max_tokens"]
    _need(_whole(out), "`max_tokens` must be a whole number from 1")
    return {**d, "max_tokens": out, "service_tier": "standard_only"}, out


def checked_contents(d, room):
    """The same for Google's generateContent."""
    _known(d, GENERATE, "a request")
    _need(isinstance(d.get("contents"), list) and d["contents"], "`contents` must be a list")
    for c in [*d["contents"], *([d["systemInstruction"]] if d.get("systemInstruction") is not None else [])]:
        _known(c, {"role", "parts"}, "content")
        _need(isinstance(c.get("parts"), list), "`parts` must be a list")
        for p in c["parts"]:
            _known(p, PART, "a part")  # no pictures, files, or what Google's own tools say
            if p.get("functionResponse") is not None:
                _known(p["functionResponse"], REPLY, "`functionResponse`")
    _need(d.get("tools") is None or isinstance(d["tools"], list), "`tools` must be a list")
    for t in d.get("tools") or ():
        _known(t, {"functionDeclarations"}, "tools other than the program's own")
    if d.get("toolConfig") is not None:
        _known(d["toolConfig"], {"functionCallingConfig"}, "`toolConfig`")
    if d.get("cacheControl") is not None:
        _need(d["cacheControl"] == {"mode": "OFF"}, '`cacheControl` can only be {"mode": "OFF"}')
    _need(d.get("serviceTier") in (None, "standard"), "only the standard service tier is possible")
    config = {} if d.get("generationConfig") is None else d["generationConfig"]
    _known(config, CONFIG, "`generationConfig`")
    _need(config.get("responseModalities") in (None, ["TEXT"]), "the gateway passes on text only, no pictures or sound")
    _need(config.get("candidateCount") in (None, 1), "only one answer for each call is possible")
    out = room if config.get("maxOutputTokens") is None else config["maxOutputTokens"]
    _need(_whole(out), "`maxOutputTokens` must be a whole number from 1")
    return {**d, "generationConfig": {**config, "maxOutputTokens": out}}, out


def _item(x):
    """One item of the input of OpenAI's Responses API."""
    _need(isinstance(x, dict), "`input` must be text or a list of items")
    kind = x.get("type", "message")
    _need(kind in ITEMS, "the gateway passes on messages, reasoning and calls of the program's own tools only")
    parts = x.get("content") if kind == "message" else x.get("output") if kind == "function_call_output" else None
    _need(parts is None or isinstance(parts, (str, list)), "the content of an item must be text")
    for p in parts if isinstance(parts, list) else ():
        _need(
            isinstance(p, dict) and p.get("type") in ("input_text", "output_text", "refusal"),
            "the gateway passes on text only, no pictures, sound or files",
        )


def checked_responses(d, room):
    """The same for OpenAI's Responses API. Nothing is stored there: what a stored conversation adds to a call could not
    be priced."""
    _known(d, RESPONSES, "a request")
    _need(
        isinstance(d.get("input"), str) or isinstance(d.get("input"), list) and d["input"],
        "`input` must be text or a list of items",
    )
    for x in d["input"] if isinstance(d["input"], list) else ():
        _item(x)
    _need(d.get("instructions") is None or isinstance(d["instructions"], str), "`instructions` must be text")
    _need(d.get("tools") is None or isinstance(d["tools"], list), "`tools` must be a list")
    for t in d.get("tools") or ():
        _need(
            isinstance(t, dict) and t.get("type") == "function",
            "only tools of type `function` are possible, not those a provider runs",
        )
        _known(t, FUNCTION, "a tool")
    for k, keys in (
        ("reasoning", {"effort", "summary", "context"}),
        ("text", {"format", "verbosity"}),
        ("prompt_cache_options", {"mode", "ttl"}),
    ):
        if d.get(k) is not None:
            _known(d[k], keys, f"`{k}`")
    _need((d.get("prompt_cache_options") or {}).get("ttl") in (None, "30m"), "only a cache of 30 minutes is possible")
    _need(
        d.get("include") in (None, [], ["reasoning.encrypted_content"]),
        '`include` can only be ["reasoning.encrypted_content"]',
    )
    _need(d.get("store") in (None, False), "the gateway stores nothing at the provider: `store` must be false")
    _need(d.get("stream") is None or isinstance(d["stream"], bool), "`stream` must be true or false")
    _need(d.get("service_tier") in (None, "default"), "only the default service tier is possible")
    out = room if d.get("max_output_tokens") is None else d["max_output_tokens"]
    _need(_whole(out), "`max_output_tokens` must be a whole number from 1")
    return {**d, "max_output_tokens": out, "store": False, "service_tier": "default"}, out


def cost_of_response(usage, price):
    """Like cost_of, for what OpenAI's Responses API reports: the cache is in input_tokens, reasoning is in
    output_tokens."""
    u = usage if isinstance(usage, dict) else {}
    details = u.get("input_tokens_details")
    count = lambda d, k: d[k] if isinstance(d, dict) and _whole(d.get(k), 0) and d[k] < 1e12 else 0
    into, out = count(u, "input_tokens"), count(u, "output_tokens")
    read = min(count(details, "cached_tokens"), into)
    wrote = min(count(details, "cache_write_tokens"), into - read)
    new = into - read - wrote
    tokens = {"input_tokens": new, "output_tokens": out, "cache_read_tokens": read, "cache_write_tokens": wrote}
    if not (into or out):
        return None, "estimate", tokens
    each, writing, cached = at(price, into)
    return (
        ((new + WRITE * wrote) * each + read * (each if cached is None else cached) + out * writing) / 1e6,
        "estimate",
        tokens,
    )


def cost_of_generate(usage, price):
    """Like cost_of, for what Google reports: what came from the cache is in promptTokenCount, thinking is not in
    candidatesTokenCount."""
    u = usage if isinstance(usage, dict) else {}
    count = lambda k: u[k] if _whole(u.get(k), 0) and u[k] < 1e12 else 0
    prompt, tools = count("promptTokenCount"), count("toolUsePromptTokenCount")
    read, out = (
        min(count("cachedContentTokenCount"), prompt),
        count("candidatesTokenCount") + count("thoughtsTokenCount"),
    )
    new = prompt - read + tools
    tokens = {"input_tokens": new, "output_tokens": out, "cache_read_tokens": read, "cache_write_tokens": 0}
    if not (new or read or out):
        return None, "estimate", tokens
    into, each, cached = at(price, prompt + tools)
    return (
        (new * into * price.get("write", 1) + read * (0.1 * into if cached is None else cached) + out * each) / 1e6,
        "estimate",
        tokens,
    )


def cost_of_message(usage, price):
    """Like cost_of, for what Anthropic reports: what came from the cache and went into it is not in input_tokens,
    thinking is in output_tokens."""
    u = usage if isinstance(usage, dict) else {}
    count = lambda d, k: d[k] if isinstance(d, dict) and _whole(d.get(k), 0) and d[k] < 1e12 else 0
    into, out, read, wrote = (
        count(u, k) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    )
    # the rest is kept for an hour, or it does not say
    short = min(count(u.get("cache_creation"), "ephemeral_5m_input_tokens"), wrote)
    tokens = {"input_tokens": into, "output_tokens": out, "cache_read_tokens": read, "cache_write_tokens": wrote}
    if not any(tokens.values()):
        return None, "estimate", tokens
    more = 1 if u.get("inference_geo") in (None, "global", "not_available") else REGION
    each, writing, cached = at(price, into + read + wrote)  # the cache counts towards the length
    return (
        more
        * (
            (into + 1.25 * short + 2 * (wrote - short)) * each
            + read * (0.1 * each if cached is None else cached)
            + out * writing
        )
        / 1e6,
        "estimate",
        tokens,
    )


def cost_of(usage, price):
    """(dollars or None, where that comes from, the tokens) from what a provider reports."""
    u = usage if isinstance(usage, dict) else {}
    amount = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e9
    part = lambda k: u[k] if isinstance(u.get(k), dict) else {}
    count = lambda d, k: d[k] if _whole(d.get(k), 0) and d[k] < 1e12 else 0
    into, out, details = count(u, "prompt_tokens"), count(u, "completion_tokens"), part("prompt_tokens_details")
    read, wrote = min(count(details, "cached_tokens"), into), count(details, "cache_write_tokens")
    wrote = min(wrote, into - read)
    tokens = {
        "input_tokens": into - read - wrote,
        "output_tokens": out,
        "cache_read_tokens": read,
        "cache_write_tokens": wrote,
    }
    if amount(u.get("cost")):
        if not u.get("is_byok"):
            return u["cost"], "provider", tokens
        # with a key of the model's maker at OpenRouter, the owner pays that maker too
        more = part("cost_details").get("upstream_inference_cost")
        if amount(more):
            return u["cost"] + more, "provider", tokens
    if into or out:
        each, writing, cached = at(price, into)
        return (
            (
                (into - read - wrote + price.get("write", 1) * wrote) * each
                + read * (each if cached is None else cached)
                + out * writing
            )
            / 1e6,
            "estimate",
            tokens,
        )
    return None, "estimate", tokens


# the kinds of calls that each provider has
KINDS = {
    "openrouter": ("chat", "embeddings"),
    "openai": ("chat", "embeddings", "responses"),
    "anthropic": ("messages",),
    "google": ("generate",),
}
# chat and embeddings go through checked() and cost_of()
CHECKED = {"messages": checked_messages, "responses": checked_responses, "generate": checked_contents}
COST = {"messages": cost_of_message, "responses": cost_of_response, "generate": cost_of_generate}


class Server(ThreadingHTTPServer):
    daemon_threads, block_on_close, request_queue_size = True, False, 256  # a swarm may call all at once


class Local(Server):
    """The same on a Unix socket, and nowhere else: for a program in a sandbox without a network."""

    address_family = getattr(socket, "AF_UNIX", None)  # not on Windows

    def server_bind(self):
        folder, name = os.path.split(self.server_address)
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:  # a socket's path may have 107 characters at most, and the folder of a run can be longer
            self.socket.bind(f"/proc/self/fd/{fd}/{name}")
        finally:
            os.close(fd)
        os.chmod(self.server_address, 0o600)
        self.server_name, self.server_port = "localhost", 0


class Gateway:
    """`connections`: {first part of the path: (provider, its key)}, `models`: {"provider:model": prices}, dollars per
    million tokens: {"input", "output"}, and if they are listed "cache_read" and, for prompts of more than `over`
    tokens, "long": {"over", "input", "output", "cache_read"}.
    `at`: the path of a Unix socket to listen on, in place of a port on this machine.
    `booked(call)` hears of every call that cost something, `full()` of the first one that no longer fits under the
    cap."""

    def __init__(self, usd, connections, models, booked, full=lambda: None, send=None, at=None):
        self.connections, self.models, self.booked, self.full = connections, models, booked, full
        self.send, self.addresses = send or client.opener(), PROVIDERS
        self.usd, self.purse, self.stopping = usd, swarm.Purse(usd, lambda line: None), threading.Event()
        # the model of a call that cost more than its listed prices allow: then the cap can be passed
        self.dearer = None
        self.calls, self.slots, self.token = {}, threading.BoundedSemaphore(AT_ONCE), secrets.token_urlsafe(32)
        handler = type("Handler", (Handler,), {"gateway": self})
        self.server = Local(str(at), handler) if at else Server(("127.0.0.1", 0), handler)
        # on a socket it has no address of its own: see sandbox.PORT
        self.url = None if at else f"http://127.0.0.1:{self.server.server_address[1]}"

    def start(self):
        threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True).start()
        return self

    def env(self):
        return {"SWINT_GATEWAY_URL": self.url, "SWINT_GATEWAY_TOKEN": self.token}

    def stop(self):
        """No call from here on. Those under way are read to their end."""
        self.stopping.set()

    def close(self):
        """Calls still without an answer count with what was set aside for them."""
        self.stop()
        self.server.shutdown()
        self.server.server_close()
        self.connections = {}  # no key stays in memory
        for token, (_, most) in list(self.purse.held.items()):
            self.settle(token, most, "estimate")

    def hold(self, who, most, call, last=True):
        """Sets the most it can cost aside, or refuses. None if it doesn't fit and this is not the `last` try."""
        if most > self.usd:
            raise Refused(
                402,
                "swint_cap",
                f"this call could cost ${most:.4f}, more than the whole cap of ${self.usd}. Lower max_tokens",
            )
        try:
            # None would stand for a call that is settled already
            token = self.purse.hold(who or "", most, None, self.stopping)
        except swarm.Spent as e:
            if not last:
                return None
            self.full()
            raise Refused(402, "swint_cap", f"the spend cap of this run is reached: {e}") from None
        except swarm.Stop:
            raise Refused(402, "swint_stopped", "this run is stopping") from None
        self.calls[token] = call
        return token

    def settle(self, token, usd, source="provider", tokens=None):
        """What a call did cost; None: nothing. Counts once, whoever comes first."""
        most = self.purse.held.get(token, (None, 0))[1]
        if self.purse.settle(token, usd, source != "provider") and usd is not None:
            if usd > most * 1.001:
                self.dearer = self.calls.get(token, {}).get("model")
            self.booked(
                {
                    "id": client.ulid(),
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    **self.calls.get(token, {}),
                    "cost_usd": round(usd, 9),
                    "cost_source": source,
                    **(
                        tokens
                        or {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
                    ),
                }
            )
        self.calls.pop(token, None)


class Handler(BaseHTTPRequestHandler):
    protocol_version, timeout, gateway = "HTTP/1.1", WAIT, None

    def log_message(self, *a):  # nothing of a request goes to the log
        pass

    def answer(self, status, body, kind="application/json", headers=()):
        self.close_connection = True
        self.send_response(status)
        for k, v in (
            ("Content-Type", kind),
            ("Connection", "close"),
            *([("Content-Length", str(len(body)))] if body is not None else []),
            *headers,
        ):
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def no(self, status, code, why, headers=()):
        try:
            kind = {"type": "error"} if self.path.startswith("/anthropic/") else {}  # Anthropic's SDK looks for this
            self.answer(
                status,
                json.dumps({**kind, "error": {"message": why, "type": "swint_gateway", "code": code}}).encode(),
                headers=headers,
            )
        except OSError:  # the program has hung up
            pass

    def do_GET(self):
        self.no(404, "not_possible", "the gateway takes only POST, for calls of a model")

    do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_GET

    def do_POST(self):
        if not self.gateway.slots.acquire(blocking=False):
            return self.no(429, "busy", f"more than {AT_ONCE} calls at the same time", [("Retry-After", "1")])
        try:
            self.call()
        except Refused as e:
            self.no(e.status, e.code, str(e))
        except OSError:  # the program has hung up
            self.close_connection = True
        finally:
            self.gateway.slots.release()

    def call(self):
        g = self.gateway
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        for own in ("x-api-key", "x-goog-api-key"):  # how the SDKs of Anthropic and Google send it
            if self.headers.get(own):
                scheme, token = "bearer", self.headers[own]
        _need(
            scheme.lower() == "bearer" and hmac.compare_digest(token.strip().encode(), g.token.encode()),
            "the token of this run is missing or wrong",
            401,
            "token",
        )
        m = re.fullmatch(
            r"/([^/?]+)/(?:v1/(chat/completions|embeddings|messages|responses)"
            r"|v1beta/models/([A-Za-z0-9._-]+):(?:(generateContent)|streamGenerateContent\?alt=sse))",
            self.path,
        )
        _need(
            m,
            "the gateway has only /<provider>/v1/chat/completions, /<provider>/v1/embeddings, /openai/v1/responses, "
            "/anthropic/v1/messages and /google/v1beta/models/<model>:generateContent or "
            ":streamGenerateContent?alt=sse",
            404,
        )
        _need(m[1] in g.connections, "there is no such provider on this machine", 404)
        (provider, key), kind = g.connections[m[1]], "generate" if m[3] else "chat" if m[2].startswith("chat") else m[2]
        _need(kind in KINDS[provider], "this provider has another path, see docs/gateway.md", 404)
        version = self.headers.get("anthropic-version") or VERSIONS[0]
        if provider == "anthropic":
            _need(version in VERSIONS, f"anthropic-version must be {' or '.join(VERSIONS)}")
            _need(
                not self.headers.get("anthropic-beta"),
                "the gateway does not pass on anthropic-beta, as a beta can have prices of its own",
            )
        size = self.headers.get("Content-Length", "")
        _need(size.isascii() and size.isdigit(), "Content-Length is missing", 411)
        _need(int(size) <= MAX_BODY, "the request is too long", 413)
        raw = self.rfile.read(int(size))
        _need(len(raw) == int(size), "the request was cut off")
        try:
            d = json.loads(raw)
            data = json.dumps(d, allow_nan=False)
        except (ValueError, RecursionError):
            raise Refused(400, "not_possible", "the request is not JSON") from None
        _need(isinstance(d, dict) and (m[3] or isinstance(d.get("model"), str)), "the request names no model")
        model, path, stream = (
            m[3] or d["model"],
            self.path.split("/v1beta/")[1] if m[3] else m[2],
            not m[4] if m[3] else bool(d.get("stream")),
        )
        price = g.models.get(f"{provider}:{model}")
        _need(price, "this model is not allowed on this machine", 403, "model")
        asked = isinstance(d.get("stream_options"), dict) and d["stream_options"].get("include_usage") is True
        agent = self.headers.get("X-Swint-Agent")
        _need(agent is None or AGENT.fullmatch(agent), "X-Swint-Agent is not the id of an agent")
        # it may all be written to the cache
        price = {**price, "write": 1 if d.get("cacheControl") else writing(provider, model)}

        def sums(room):
            """(what to send on, the most it can cost), if an answer that the program set no limit for may have `room`
            tokens."""
            b, out = CHECKED[kind]({**d}, room) if kind in CHECKED else checked(kind, provider, {**d}, price, room)
            shaped = (
                (b.get("output_config") or {}).get("format")
                or (b.get("text") or {}).get("format")
                or (b.get("generationConfig") or {}).get("responseMimeType")
            )
            size = len(raw) + (UNSEEN * (bool(b.get("tools")) + bool(shaped)) if kind in CHECKED else 0)
            dear = (
                {**price, **(price.get("long") or {})}
                if size > (price.get("long") or {"over": size})["over"]
                else price
            )
            # no token is shorter than a byte. What is written to a cache can cost twice as much as other input
            return b, (
                size * dear["input"] * (2 if '"cache_control"' in data else price.get("write", 1))
                + out * dear["output"]
            ) / 1e6 * (REGION if provider == "anthropic" else 1)

        token, d, most = self.room(
            sums, price.get("max_output"), {"agent": agent, "provider": provider, "model": model[:128]}
        )
        try:
            if select.select([self.connection], [], [], 0)[0] and not self.connection.recv(1, socket.MSG_PEEK):
                return g.settle(token, None)  # it hung up while it waited for its turn
            self.forward(
                f"{g.addresses[provider]}/{path}",
                headers_for(provider, key, version),
                key,
                d,
                price,
                token,
                most,
                asked,
                kind,
                stream,
            )
        except BaseException:  # whatever went wrong, it may have been charged. Does nothing if it is settled
            g.settle(token, most, "estimate")
            raise

    def room(self, sums, can, call):
        """Sets the cost of a call aside. If the program set no limit, the answer gets what the model can write
        (`max_output`), less if 16 such calls would not fit at once, but not under swarm.ROOM: from there calls take
        turns. Only when less is left of the cap it gets that."""
        g, one = self.gateway, sums(1)[1]
        # what one more token costs. 0: the program set the limit, or output is free
        each, before = sums(2)[1] - one, None
        if each <= 0:
            d, most = sums(min(can or swarm.ROOM, swarm.ROOM))
            return g.hold(call["agent"], most, call), d, most
        while True:
            left = g.purse.unspent()
            want = min(can or swarm.ROOM, max(swarm.ROOM, int((left / swarm.AT_ONCE - one) / each)))
            room = max(min(want, int((left * 0.98 - one) / each)), min(want, swarm.LEAST))
            d, most = sums(room)
            token = g.hold(call["agent"], most, call, before is not None and room >= before)
            if token:
                return token, d, most
            before = room  # others spent some while it waited: ask for less

    def forward(self, url, headers, key, d, price, token, most, asked, kind, stream):
        g = self.gateway
        req = urllib.request.Request(
            url, data=json.dumps(d).encode(), method="POST", headers={**headers, "Content-Type": "application/json"}
        )
        try:
            r = g.send.open(req, timeout=WAIT)
        except urllib.error.HTTPError as e:  # refused: no charge
            g.settle(token, None)
            return self.refusal(e, key)
        except urllib.error.URLError:  # it never got the whole request
            g.settle(token, None)
            return self.no(502, "unreachable", "the provider could not be reached")
        except Exception as e:
            return self.lost(token, most, e)
        with r:
            if stream:
                return self.stream(r, price, token, most, asked, kind)
            try:
                body = r.read(MAX_ANSWER + 1)
                answer = json.loads(body)
                if len(body) > MAX_ANSWER or not isinstance(answer, dict):
                    raise ValueError
            except Exception as e:  # urllib lets several kinds through
                return self.lost(token, most, e)
        usage = answer.get("usageMetadata" if kind == "generate" else "usage")
        usd, source, tokens = COST.get(kind, cost_of)(usage, price)
        g.settle(token, most if usd is None else usd, source, {**tokens, **swarm.how_it_ended(answer, usage)})
        self.answer(200, body.strip())

    def lost(self, token, most, e):
        self.gateway.settle(token, most, "estimate")
        self.no(
            502,
            "no_answer",
            f"no usable answer from the provider ({type(e).__name__}). It counts with the most it can cost",
            [("X-Swint-Cost", f"{most:.9f}")],
        )

    def refusal(self, e, key):
        """What the provider said, without the key. About the key itself only that it was refused."""
        if e.code in (401, 402, 403):
            return self.no(
                502 if e.code != 402 else 402,
                "provider_key",
                f"the provider refused this machine's key (HTTP {e.code})",
            )
        try:
            said = e.read(65536)
            if b"API_KEY_INVALID" in said:  # Google says it with a 400
                return self.no(502, "provider_key", f"the provider refused this machine's key (HTTP {e.code})")
            d = json.loads(said)
            why = d["error"]["message"] if isinstance(d["error"], dict) else d["error"]
        except Exception:
            why = None
        after = e.headers.get("Retry-After", "") if e.headers else ""
        self.no(
            e.code if 400 <= e.code < 600 else 502,
            "provider",
            f"the provider answered HTTP {e.code}"
            + (f": {redact_text(why.replace(key, '[key]'))[:1000]}" if isinstance(why, str) else ""),
            [("Retry-After", after)] if after.isascii() and after.isdigit() else (),
        )

    def stream(self, r, price, token, most, asked, kind):
        """Passes events on as they come. If the program hangs up, the rest is still read, for what it cost."""
        usage, here, size, whole, so_far, cost, how = None, True, 0, False, {}, COST.get(kind, cost_of), {}

        def put(line):
            nonlocal here
            try:
                if here:
                    self.wfile.write(line)
                    self.wfile.flush()
            except OSError:
                here = False

        try:
            self.answer(200, None, "text/event-stream", [("Cache-Control", "no-cache")])
        except OSError:
            here = False
        try:
            while True:
                line = r.readline(MAX_ANSWER)
                size += len(line)
                if not line or size > MAX_ANSWER:
                    break
                d = None
                if line.startswith(b"data:"):
                    try:
                        d = json.loads(line[5:])
                    except ValueError:
                        whole = whole or line[5:].strip() == b"[DONE]"
                how.update(swarm.how_it_ended(d, None))
                if kind in CHECKED:  # these tell totals so far. Without the end, nobody knows how much it wrote
                    so_far, over, whole = (
                        self.progress(kind, d, so_far, whole) if isinstance(d, dict) else (so_far, False, whole)
                    )
                    usage = so_far if over or usage is not None else None
                elif isinstance(d, dict) and d.get("usage"):
                    usage = d["usage"]
                    if not asked and d.get("choices") == []:
                        continue  # it did not ask for it, and may not expect an event without an answer
                if whole and token is not None:  # booked before the program hears that it is over
                    self.ended(token, cost(usage, price), most, {**how, **swarm.how_it_ended(None, usage)})
                    token = None
                put(line)
        except Exception:  # it broke off: what it reported until then counts, or else the most
            pass
        if token is not None:
            self.ended(token, cost(usage, price), most, {**how, **swarm.how_it_ended(None, usage)})

    @staticmethod
    def progress(kind, d, so_far, whole):
        """(what it used so far, whether the answer is complete, whether nothing more follows) after one event."""
        if kind == "generate":  # it doesn't say which event is the last, so the rest is read too
            u, L = d.get("usageMetadata"), d.get("candidates")
            over = any(isinstance(c, dict) and c.get("finishReason") for c in L) if isinstance(L, list) else False
            over = over or isinstance(d.get("promptFeedback"), dict) and bool(d["promptFeedback"].get("blockReason"))
            return {**so_far, **u} if isinstance(u, dict) else so_far, over, False
        event = d.get("type")
        if kind == "responses":  # only the last event says what was used, with the whole answer in it
            last = event in ("response.completed", "response.incomplete", "response.failed")
            u = d["response"].get("usage") if last and isinstance(d.get("response"), dict) else None
            return u if isinstance(u, dict) else so_far, last, last
        part = d.get("message") if event == "message_start" else d
        u = part.get("usage") if isinstance(part, dict) else None
        if isinstance(u, dict):
            so_far = {
                **so_far,
                **{k: v for k, v in u.items() if v is not None},
                "told": so_far.get("told") or event == "message_delta",
            }
        over = (
            event == "message_stop"
            or event == "message_delta"
            and isinstance(d.get("delta"), dict)
            and bool(d["delta"].get("stop_reason"))
        )
        return so_far, over and bool(so_far.get("told")), whole or event == "message_stop"

    def ended(self, token, cost, most, how):
        usd, source, tokens = cost
        self.gateway.settle(token, most if usd is None else usd, source, {**tokens, **how})
