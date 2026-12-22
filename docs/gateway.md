# The model gateway, version 1

`swint runner` makes the model calls of a run itself, so that the spend cap and the spend shown rest on what swint measured, not on what a template reports.

## What a program sees
The runner starts one gateway for each live run, on `127.0.0.1` with a port of its own, and gives the program two variables:

| Variable | What it is |
|---|---|
| `SWINT_GATEWAY_URL` | for example `http://127.0.0.1:40123`, without a slash at the end |
| `SWINT_GATEWAY_TOKEN` | works only there, only for this run, and only until it ends |

Use them like the provider's own address and key: `$SWINT_GATEWAY_URL/openrouter/v1` or `$SWINT_GATEWAY_URL/openai/v1` as the base URL, the token as the API key (`Authorization: Bearer`). Then `chat/completions` and `embeddings` work as the
provider documents them, with model ids as that provider writes them. An optional header, `X-Swint-Agent: researcher-2`, says which agent a call is for. In a dry run neither variable is set, since no model is called.

For a program in the sandbox, which is built but not in use (`trust.md`), the gateway can also listen on a Unix socket and on no port. What the program sees is the same.

**OpenAI** has a newer format as well: `$SWINT_GATEWAY_URL/openai/v1/responses`, the Responses API, streams included. Its newer models use tools only there. Nothing may be stored at OpenAI, so a program sends the whole conversation each time.

**Anthropic** has its own format: `$SWINT_GATEWAY_URL/anthropic/v1/messages`, the Messages API as documented, streams included. For Anthropic's SDK, the base URL is `$SWINT_GATEWAY_URL/anthropic` and the API key is the token. Its OpenAI-compatible way in isn't offered:
Anthropic calls it a way to test models, and it reports nothing about the cache.

**Google** too: `$SWINT_GATEWAY_URL/google/v1beta/models/MODEL:generateContent`, or `:streamGenerateContent?alt=sse` for a stream. For Google's SDK, the base URL is `$SWINT_GATEWAY_URL/google` and the API key is the token. Google recommends its newer Interactions API, but says that this one stays fully supported. The newer one can continue
a conversation that is stored at Google, so the gateway could not tell what a call can cost at most.

## What the owner of the machine lists
In `runner.json`. A template uses the gateway if it says `"gateway": true`.

    "gateway": {
      "models": {"openrouter:maker/model": {"input": 0.3, "output": 1.2}, "openai:text-embedding-3-small": {"input": 0.02, "output": 0},
                 "anthropic:MODEL": {"input": 3, "output": 15}, "google:MODEL": {"input": 2, "output": 12, "cache_read": 0.2, "long": {"over": 200000, "input": 4, "output": 18}}}
    }

Prices are the highest allowed, in dollars per million tokens. Two are optional:
- `max_output`: the most tokens the model can write in one answer, from its provider's page. Left out, 32,000 is used where a program sets no limit, so a model that can write less needs it.
- `cache_read`: for what is read from the provider's cache. Left out, it counts as a tenth of the input price at Anthropic and Google, the most they charge, and as ordinary input at OpenAI.
- `long`: for a model that costs more for long prompts. With more than `over` tokens, the cache included, all of the call counts at these prices. `swint runner --check` names models known to need it.

**The keys** are added on the machine, once for each provider:

    swint key add openrouter        # asks for the key without showing it; a script can pass it on standard input
    swint key list                  # provider, last four characters, when it was added, and the limit and use where the provider tells them
    swint key remove openrouter

- They are kept in `~/.config/swint/keys.env`, which only this user can read, as `OPENROUTER_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` and `GEMINI_API_KEY`. `"env_file": "/srv/keys/models.env"` and `"keys": {"openrouter": "MY_NAME"}` in the gateway section name another file
  or other variables, and `swint key` follows them. A file edited by hand works as before.
- `add` first asks the provider with a call that costs nothing: OpenRouter's `GET /key`, which also tells the limit, or the `GET /models` of the others. It saves nothing that the provider refuses, and warns about an OpenRouter key without a limit.
- The runner reads them at the start of each live run, so a new key needs no restart. A change in `runner.json` does.
- A key only opens what `models` lists. It never changes models, prices or caps.
- `swint runner --check` names a provider whose key is missing, with the command that adds it.
- For a provider without a key here, the runner can use one that is stored in swint, if its owner allows it (`stored-keys.md`). The gateway then has that key in memory for one live run.

The template's own `env_file` may still hold other things it needs, but the runner refuses to start if one of the gateway's keys is in there.
For designs from the console, nothing changes in the config: their connections and models go through a gateway too, and `swint.swarm` no longer gets a key.

## What happens to a call
1. The token, the path, the model and every field of the request are checked. Only known fields pass.
2. The most it can cost is set aside: every byte of the request as an input token, and the output limit as output, times the number of answers asked for. A call without an output limit gets one: what the model can write (`max_output`), less if 16 such calls would not fit under the cap at once, but not under 32,000 tokens. From there calls take turns, and only when less is left of the cap a call gets less, down to 4,096. How an answer ended (`finish_reason`) and how many tokens went into reasoning are written to the run's `calls.jsonl`, where the provider says so.
   If that is more than is left, it waits for calls under way, which usually cost less than was set aside for them. If there are none, it is refused with HTTP 402 and the code `swint_cap`, and the runner stops the run.
   A call that would not fit into the whole cap is refused the same way, but does not stop the run.
3. It goes to the one address of that provider with the real key. With OpenRouter the listed prices go along as `max_price`.
4. What the provider reports is booked. OpenAI, Anthropic and Google report tokens and no price, so there the tokens count at the listed prices, marked as an estimate. Without either, what was set aside is booked, as an estimate.

If a provider reports more than the listed prices allow, the set-aside was too small, and calls under way can pass the cap. That gets a warning of its own. The cap is only as good as the prices the owner listed.

Streams are passed on as they arrive. If the program hangs up, the gateway reads the rest, so that the cost is known. The gateway never repeats a call: the program's own retries are calls like any other. Calls may run in parallel, 64 at a time; more get HTTP 429.

**The day's limit** holds because a live run counts at its full cap from its start, so no run can be started that could pass it.

**Refused by name:** other paths (`images`, `audio`, `files`, `batches`), pictures, sound and files in messages, web search and other tools the provider runs and charges for, plugins, presets and lists of fallback models, service tiers, and any field the gateway doesn't know.

## OpenAI's prices
List the model's ordinary prices for input and output, and `cache_read` from its page. The rest as OpenAI published it on 2026-12-19:
- **What GPT-5.6 and later write to the cache costs 1.25 times the input price.** They write by themselves, and the answer says how much. What is set aside counts all input 1.25 times.
- **Reasoning** is output, as OpenAI reports it.
- **GPT-5.4 and later** (not mini and nano) cost more above 272,000 tokens, so they need `long`.
- **In a stream** the cost is known only from the last event. If it breaks off before that, the call counts with the most it can cost.
- **The service tier** is always the default one, whatever the project is set to, as the others have prices of their own.
- **Refused by name in the Responses API:** storing, and continuing a conversation stored there, since what it adds to a call could not be priced; OpenAI's own tools such as web search; pictures, sound and files; pro mode and persistent reasoning; a cache of 12 hours; calls in the background.
- An address for one region, which costs 10% more, isn't used.

## Anthropic's prices
List the model's ordinary prices for input and output. The gateway works out the rest, with the factors that Anthropic published on 2026-12-19:

| What | Counts as |
|---|---|
| Written to the cache | 1.25 times the input price for 5 minutes, 2 times for an hour, or if it doesn't say which |
| Read from the cache | 0.1 times, or what `cache_read` says. Some models cost less |
| Thinking | output, as Anthropic reports it |
| US-only inference, which a workspace can be set to | 1.1 times everything, if the answer says so |

- What is set aside always includes the 1.1, the 2 if the request uses the cache, and 1,000 tokens each for tools and for an output format, since both add input that isn't in the request.
- **Claude Haiku 5.5** costs more above 100,000 tokens, so it needs `long`.
- **In a stream** the output is known only at the end, when a reason for stopping or the last event arrives. If it breaks off before that, the call counts with the most it can cost.
- **Refused by name:** tools that Anthropic defines or runs, pictures and documents, fast mode, a region, containers, MCP servers, and beta features (`anthropic-beta`). The standard service tier is always asked for.
- **The key** should belong to one workspace, with a spending limit there. A key for a whole organization doesn't work, as each request would have to name a workspace.

## Google's prices
Thinking is output. What its own tools add counts as input. The rest as Google published it on 2026-12-19:
- **From 2027-01-12, Gemini 4 charges 1.25 times the input price for what it writes to its cache.** It writes by itself, and the answer doesn't say how much. So from that day all input that was not read from the cache counts 1.25 times, unless the request says `"cacheControl": {"mode": "OFF"}`. Gemini 3 and earlier stay as they are.
- **Gemini 3.1 Pro** costs more above 200,000 tokens, so it needs `long`.
- **Some prices change on 2027-01-01.** Prices listed here don't change by themselves.
- **In a stream** the call counts in full only if an answer came with a reason for stopping. Otherwise it counts with the most it can cost.
- **Refused by name:** Google's own tools such as search and code execution, stored caches (`cachedContent`), pictures, sound and files, more than one answer, the flex and priority tiers, and names in snake_case, which Google would take as well. List only models that answer with text.
- **The key** should belong to a project of its own with a spend cap. Google says that such a cap can be passed for about 10 minutes. Without billing, Google may use what is sent to improve its products.

## What swint gets
The runner sends each call with its agent, model, tokens, cost and the source of the cost, under its own key. The program's key for the run cannot send these. For such a run, the calls the gateway measured are the only ones counted, on the run page and in the Overview;
the program's `model_call` events stay in the log but are not added.

The `spend` lines of the program stay allowed and become a comparison. If their sum differs from what was measured by more than a cent and more than 5%, there is a warning: more than measured can mean that calls went around the gateway.

Warnings come at 80% of the cap and when it is reached.

## What it does not protect against
The program gets no model key, but without a sandbox it runs as the same user as the runner. **It could read the file with the keys, or any other key it finds on the machine, and call a provider directly.** swint would not see that. So this makes the cap hold for programs
that are wrong, not for programs that are hostile. Keep the limit on the provider's key. The sandbox closes this.
