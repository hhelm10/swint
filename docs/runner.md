# Runner: starting a swarm from the console

How an operator launches a research swarm from the console, how it runs on a machine of their own, and how their decisions reach it.

    operator ─ console backend ─ API ─────────── swint runner ─ stdin/stdout ─ template process ─ model providers
               signs             stores, relays   verifies,      (local)        agents, broker,
                                                  starts, kills                 detectors
                                       ▲                                              │
                                       └──────── events, with a key for this run ─────┘

- **The console backend** signs commands with the project's control key, after checking who is asking.
- **The API** stores and relays them. It cannot make or change one.
- **`swint runner`** runs on the operator's machine and only makes outbound HTTPS connections. It checks each command and starts, steers and kills processes.
- **The template process** is the operator's own program. It runs the agents and reports to swint as any run does (`swarms.md`).

## What it must guarantee
1. Nothing starts unless a pinned control key signed it, for this runner, and the runner's own config lists that template or allows designs.
2. The network never supplies a command, a path, an environment variable or a file. It can only fill in values that the template and the config leave open,
   or bring the prompts and structure of a design.
3. Model keys and research code stay on the runner's machine. swint gets the template, the parameters and the run's events.
4. Limits set on the machine (dollars, minutes, how many at once) hold whatever is signed.
5. A launch starts at most once.
6. A dry run is the default. Live needs the operator's choice in the signed command, `live` in the runner's config, and a finished dry run of the same template file on that runner.
   The runner knows the file by its SHA-256. It does not notice a change in the program. A live design runs by itself first instead (see Designs).

It does **not** sandbox the template process. That is the operator's own code, run as the same user as the runner, so it could read the runner's files. A template whose agents get a shell or free file
access must not be listed until there is a sandbox. We recommend a user account for the runner alone.

## The runner's config
`~/.config/swint/runner.json`, written by the person at the machine. The runner refuses to start if this file, an env file or an entry point can be written by others, or if an env file can be read by others. That covers every folder and symlink
on the way from `/`: each must belong to root or to the user of the runner, and no one else may write to it, except in a sticky folder such as `/tmp`. It covers the files named in `command`, not what they load in turn:
the interpreter in a script's first line, or the packages it imports. Keep those where others cannot write, too.

    {"name": "lab-1",
     "project": "<id of the project>",
     "pins": ["swint-control-v2:<64 hex digits>"],
     "trust_console_launches": false,
     "max_running": 1,
     "max_usd_per_day": 5,
     "templates": [{
       "file": "/srv/search/template.json",
       "command": ["/srv/search/.venv/bin/python", "/srv/search/run.py"],
       "cwd": "/srv/search",
       "gateway": true,
       "live": true, "max_usd": 1, "max_minutes": 60,
       "change": {"types.researcher.n": {"min": 2, "max": 8}, "schedule.rounds": {"min": 1, "max": 10}}}],
     "gateway": {"models": {"openrouter:maker/model": {"input": 0.3, "output": 1.2}}}}

- `project` must be the project in every command. It stops a command signed for another project of the same console.
- **`trust_console_launches`** is `false` unless it is set. The runner then accepts decisions and stops, but refuses every launch.
- `max_usd_per_day`, and `max_usd` and `max_minutes` of each template, are required. They have no default.
- `allow_inject` (false unless set) lets the operator send a message to one agent in the name of another, where the design allows it too. `operator_messages`, such as `{"seconds_between": 5, "per_run": 100}`,
  limits how many messages of either kind a run gets. Without it there is no limit. One over the limit is refused, not queued (PROTOCOL.md, section 9.5).
- With `"gateway": true`, the runner makes the template's model calls through its gateway, for the listed models at no more than the listed prices. The keys are added with `swint key add openrouter`, `openai`, `anthropic` or `google`
  (`gateway.md`). An `env_file`, with an absolute path, is for other settings a template needs, or for the model keys of a template that calls the models itself.
- `"stored_keys": ["openrouter"]` (none unless set) lets live runs use a key that is stored in swint, where this machine has none of its own for that provider. The key service must know the machine:
  `swint runner` prints the command for that (`stored-keys.md`).
- `command` is a list with absolute paths. There is no shell and nothing is filled into it. Nothing from a launch appears in arguments or in the environment.
- `file` is a template as in `swarm-spec.md`. The runner sends its exact bytes to swint, so **prompts in a template are visible to everyone who can read the project**. Anything that must stay private belongs in the entry point.
- `change` lists which parts of the swarm a launch may change besides the template's `fields`, each with `min` and `max` or a list of allowed values. Everything else is fixed.
- The process gets a small fixed environment (`PATH`, `HOME`, `LANG`) and its `env_file`, if it has one. It never gets the runner's own key, which
  `swint login --runner` saves apart from the machine's other one.

**Fields are checked without a JSON Schema library,** since the client has no dependencies. The runner understands `type`, `enum`, `const`, `minimum`, `maximum`, `minLength`, `maxLength`,
`required`, `properties`, `additionalProperties`, flat `items`, `maxItems`, and `format: date`. It ignores `title`, `description` and `default`, and refuses to list a template that uses any other keyword.
Text fields must have a `maxLength`.

## Designs
A design is a swarm described in the console's New swarm flow: models, agent types, counts, prompts, rounds, limits and
topology (`swarm-spec.md`). swint brings the program that carries it out, `swint.swarm`, so nobody has to write one. Templates with
a program of their own stay, for research code that a design can't describe.

A part of `runner.json` allows them. Without it, the runner refuses every design.

    "designs": {
      "live": false, "max_usd": 1, "max_minutes": 60, "max_agents": 20,
      "models": {"openrouter:deepseek/deepseek-v4.1-flash": {"input": 0.3, "output": 1.2}}}

- `live` is false unless set. `max_usd`, `max_minutes` and `max_agents` (1 to 500) are required.
- `models` gives, for each model, the most it may cost in dollars per million tokens. The program sets money aside by these prices,
  and tells OpenRouter not to use a dearer host. Models of `openrouter`, `anthropic`, `openai` and `google` are possible, such as
  `"anthropic:claude-haiku-5-5"`.
- The key is added on the machine with `swint key add` (`gateway.md`), or comes from swint for one run (`stored-keys.md`). The program and
  the agents never get it. `"env_file"` and `"connections": {"openrouter": "MY_NAME"}` may name another file or variable; a connection
  with another name says whose it is: `"connections": {"work": {"provider": "anthropic", "key": "MY_NAME"}}`.
- The runner tells swint which connections and providers it has a key for, by name only: never the names of variables or where the
  file is. The console offers what is on that list, and greys out the rest with the reason. A design that asks for anything else is
  refused by the runner, whatever the console showed.

**The launch.** The console stores the design with the API (`POST /v1/designs`) and signs its SHA-256, the runner, the mode and the
limits. The runner fetches the design, checks the hash, checks it against the schema, the rules of `swarm-spec.md` and the list above,
and only then starts. So the API can't swap a prompt. A live launch first runs the same design by itself with scripted agents, for at
most 3 rounds and with no model call. If that fails, nothing is spent.

**`swint.swarm`** is part of the client and speaks `runner-protocol.md`, so stopping, limits, alerts and decisions work as for any run.
- One process. Its agents are loops of model calls (`messages-loop`), with no shell, no files and no network of their own. Every message
  goes through the program, which checks the design's edges and grants, and reports exact edges.
- It makes the model calls itself, through the gateway. Before each one it sets aside the most that call can cost, and doesn't make it if
  that would pass the cap. Once the call is done, what the provider says it cost replaces the reserved amount. Where the provider says
  nothing, the estimate stays, marked as one.
- A part of a design that it can't carry out yet is refused by name. Sources and stores are not there yet.
- **Claude Code, Codex and other harnesses with a shell can't be launched yet.** On the runner's machine they could read its keys, so they
  need a sandbox for each agent first. Until then the console greys them out: "needs a sandbox".

**What this changes in security:** a design can bring prompts and a structure, never a command, a path, a key or a program. Whoever takes
over the console's backend, or steals an operator's session, could run prompts of their own choosing on the listed models, and spend up
to `max_usd_per_day` every day until somebody notices. They still could not run a program, reach a file or a key, or use another model.
The runner keeps the name in `by` in its own record of each launch, on its own disk, where the console can't change it. If the backend
itself is taken over, that name can be false.

## Keys and scopes

| Key | Held by | May |
|---|---|---|
| `runner`, new, for one project | the runner | register itself, send heartbeats, fetch commands meant for it and the public control keys, report the state of its own runs, and get a run key for a launch addressed to it |
| run key: `ingest` and `broker`, new | one template process | report events and exact edges **for that one run** |
| `control`, exists | the console backend | submit signed commands |
| `read`, exists | the console backend | see runners, launches and runs |

- A runner key cannot read transcripts, submit commands, or write to another run. A runner is tied to the key it registered with, so a second key cannot take over its name.
- A run key is made when the runner accepts the launch. The server stores only its SHA-256. What the run is called, its spec, its mode and how it ended stay the runner's to report. It ends with the run, or at the launch's time limit plus 10 minutes. It travels to the process on stdin,
  because arguments and environments are easier for other programs to read.
- Today's `api_keys` can be written only by an administrator. Run keys get their own table, so that this stays so.

## Commands
The envelope, both signatures and all checks stay as in PROTOCOL.md, section 5. Two operations are new. `run` is the run's id, which the console backend chooses for a launch.

| Op | `args` | Expires |
|---|---|---|
| `launch` | `runner`, `template`, `template_sha256`, `name`, `fields`, `change`, `mode` (`dry-run` or `live`), `usd`, `minutes` | 10 min |
| `decide` | `alert`, `action`, `agent`, `text` (for `message` and `reassign` only), `shown` | 1 h |
| `stop` | none, as today. For a runner it ends the whole run | 24 h |

**`launch`.** The whole spec is not sent. The runner builds it from its own copy of the template, plus `fields` and `change`, so a launch cannot bring in a prompt, a tool or a grant that the template
doesn't have. `template_sha256` is over the template's bytes as the operator saw them. If the API showed the console a different one, the runner refuses. `usd` is required in live mode. Both limits
must be within the config's. The finished spec is stored with the run, so the run page shows what really ran.

**`decide`.** `action` is `allow`, `refuse`, or one of the commands the detector recommended, and it must be among those the process offered for that alert. `agent` must be the agent the alert is about.
`shown` is the SHA-256 of what stood beside the buttons (alert id, agent, summary, offered actions), as JSON with sorted keys and no spaces. The runner works out the same from what the process told it,
so the API cannot show one alert and have another decided. The first accepted decision on an alert counts. `cut` is never among the recommendations, so it cannot be decided this way; it stays out of version 1.

**The runner also rejects** a command for another runner, a run id it has used before or that is not plain letters, digits, `-` and `_` (it names a folder), a launch over `max_running` or the day's budget, and a template that is listed no longer or has changed.
Accepted ids are written to disk **before** anything starts. A crash in between means the launch is lost, never repeated.

## Who signs
**For now the console backend signs,** as it does for stop and message. A launch needs the operator role, a sign-in within the last 8 hours, the same-origin check, and a confirmation that names
the runner, the template, the mode and the spend cap.
Of the answers to an alert, `allow`, `message` and `reassign` need that recent sign-in too; `refuse`, `pause` and `stop` do not.

Signing in the browser would be better, because then a taken-over backend could not launch. It isn't possible yet without writing ML-DSA ourselves: we know of no browser support broad enough to rely on. The
fallback for those who want it is a **local signer**: `swint sign` on the operator's own computer, with its own key, pinned by the runner. The envelope already allows this; it is not part of version 1.

For that reason launches are off until the person at the machine sets `trust_console_launches`. **What remains:** with it on, whoever takes over the console backend can start any listed template with parameters of their choosing,
or a design within the `designs` part, and spend up to the machine's daily limit.

## Limits and the spend cap
The runner kills the run at the first of: the launch's `usd`, its `minutes`, a signed `stop`, or, in a live run, 30 minutes without reaching swint. It reports that as stopped (lost contact) once it reaches swint again.

**How the runner knows what was spent:** the process tells it, with one line for each call. The runner doesn't see the calls themselves, so this is as reliable as the template's own code. To keep it honest:
- A call whose cost the provider doesn't report is sent as an upper estimate and marked as one. A live run that reports a call without any amount is stopped.
- The run page says "cap as reported by the template".
- The cap can be passed by the calls already under way when it is reached. A template should leave room for them and start no call that could cross it.
- The day's budget covers any 24 hours, not a calendar day. It counts a run at its full cap until it finishes cleanly, then at what it reported. A live run that never sent a `spend` line counts in full.
- **Set a limit at the provider too**, on a key used only for this. That one holds even if the template's code is wrong.

With the gateway (`gateway.md`) the runner makes the calls itself and holds the key, and the cap rests on what it measured. Designs from the console always use it, a template if its entry says `"gateway": true`. Without a sandbox it holds against mistakes, not against a program that looks for keys.

**Killing** means a `stop` line, SIGTERM to the process group after 5 seconds, and SIGKILL 10 seconds later. A program that breaks the protocol gets no line. On Linux the runner also finds processes that left the group,
by a random value in their environment; a program that removes it on purpose escapes this, and so does any that leaves its group on another system. If the runner itself dies, the process sees its stdin close
and must stop. When the runner starts again, it kills what is left of its earlier runs and reports them as failed; it never takes one over.

## Between the runner and the template process
Lines of JSON over stdin and stdout, described in `runner-protocol.md`. We chose this over a socket because nothing else can connect to it, and closing it is a clear signal.
A line the runner cannot read stops the run, since a lost `spend` line would undermine the cap. stderr goes to a log file that only the user can read. It is not sent to swint, because it may hold secrets.

What comes of a decision is reported as events by the process: the decision, with the alert as its parent, then a receipt with that decision as its parent. Until the receipt arrives, the console shows the decision as
"not confirmed".

## States of a run

    requested → accepted → running → finished | stopped | failed
              ↘ refused, or expired

- `requested` is the stored command, and `expired` follows if no runner accepts it within its 10 minutes. The runner reports every other state, with a reason for `refused`, `stopped` (operator, spend, time, lost contact, runner shut down) and `failed` (exit code).
- The server accepts only steps forward, and only from the runner the launch was for.
- The runner sends a heartbeat every 15 seconds, with its runs and what each has spent. After 60 seconds without one, the console says that the runner is silent and since when. It doesn't call the run failed, because it may still be working.

## API

| Endpoint | Scope | |
|---|---|---|
| `PUT /v1/runner` | `runner` | register: name, version, templates with their bytes and limits |
| `POST /v1/runner/heartbeat` | `runner` | states and spending of its runs |
| `GET /v1/runner/commands?after=` | `runner` | launches for this runner, and later commands for its runs |
| `POST /v1/runner/runs/{run}/key` | `runner` | the run key, once per launch |
| `POST /v1/runner/runs/{run}/calls` | `runner` | model calls that its gateway measured |
| `POST /v1/runner/runs/{run}/state` | `runner` | a step forward, with its reason |
| `GET /v1/runners`, `GET /v1/launches?run=` | `read` | for the console |
| `GET /v1/designs/{sha256}` | `read` | the text of a design that was launched, to launch it again |
| `GET /v1/runners/{name}/templates/{template}` | `read` | one template with its text, whose hash a launch signs |

Launching uses the existing `POST /v1/commands`. The runner also needs `GET /v1/control-keys`. New tables: `runners`, `launches`, `run_keys`, all with row-level security. Launches, decisions and stops are in the audit log, as every command is.

## What remains possible

| If this is taken over | It can | It cannot |
|---|---|---|
| API or database | hold back commands, a stop included; fake states and events; show a false template or alert | launch, decide or stop; get model keys. A command based on a false template or alert is refused |
| Console backend, or an operator's session | launch listed templates, and designs where the config allows them, within the machine's limits; decide; stop | go over those limits, add a template, run a program, reach a file or a key, use a model that isn't listed |
| A runner key | register as a runner, report false states, get keys for launches addressed to it | sign anything, read transcripts |
| A run key | report false events for that run until it ends | reach another run |
| An agent, through its text | try to mislead the person or the model that reads it | decide, launch or add an action to the list |
| The template's code, or the runner's machine | everything that user can do there, including ignoring the cap | command another runner |

Because the API can hold back a stop, the limits on the machine are what finally ends a run.

## What a person has to set up
1. On the API: a `runner` key for the project, created by the operator and sent straight into the runner's machine. Keys with `control` for the console backend, and its control key registered for the project.
2. On the runner's machine: swint, installed as in `client/README.md`, the config above, and
   `swint runner`. `swint runner --check` reads the config, lists what could be launched, notes what is missing for live runs, and starts nothing.

## Models of OpenAI
`swint.swarm` calls them through the gateway in the format of OpenAI's Responses API. OpenAI's newer models don't use tools in the older chat format.
- **Nothing is stored at OpenAI** (`store: false`), so each call sends the whole conversation. Reasoning comes back encrypted, and goes back unchanged and in its place, like every other part of an answer.
  With `store: false` OpenAI sends the encrypted reasoning by default and calls asking for it a legacy option that it still accepts ([reasoning](https://developers.openai.com/api/docs/guides/reasoning), read on 2026-12-19). The program asks anyway, as no turn with a tool could go on without it.
- **A conversation only grows.** GPT-6.2 and later drop reasoning when something before it has changed. So what an agent is told at the start is the first message, and an agent has the same tools in every call. The last call of a turn may use none.
- **Settings:** `effort` and `max_output_tokens`. Only GPT-4 and earlier take a `temperature`, and they take no `effort`. GPT-5 and 5.1 take an effort up to `high`, GPT-5.2, 5.4 and 5.5 up to `xhigh`, later ones up to `max`. A design that asks for anything else is refused with the reason, as is `seed` or a `route`.
- **Cost** is counted from OpenAI's token counts at the prices listed on the machine, so it is marked as an estimate. Reasoning counts as output. Newer models write to a cache by themselves: a conversation that is read again costs less, and what is new in it a quarter more.
- If an answer is cut off without any text, the second try asks for less effort. OpenAI may then drop the earlier reasoning for that one call.
- An answer that OpenAI's content filter stops is recorded as declined, and the swarm goes on. Half a call of a tool, cut off at the limit, is not carried out.
- Tested against a stand-in that checks conversations as described above. No real model has been called.

**Pages used, read on 2026-12-19**, all under `developers.openai.com/api`: [the Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create),
[reasoning](https://developers.openai.com/api/docs/guides/reasoning), [keeping the prefix unchanged](https://developers.openai.com/api/docs/guides/keep-prefix-unchanged),
[function calling](https://developers.openai.com/api/docs/guides/function-calling), [prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching),
[prices](https://developers.openai.com/api/docs/pricing), [data residency](https://developers.openai.com/api/docs/guides/data-residency) and the page of each [model](https://developers.openai.com/api/docs/models) named above.

## Models of Google
`swint.swarm` calls them through the gateway in the format of Google's `generateContent`. Google recommends its newer Interactions API for new programs and says that this one stays supported. The gateway passes on only this one, as it can put a price on it.
- **Every part of an answer goes back unchanged.** A part can carry a thought signature, which stands for the model's reasoning. Since Gemini 3, Google refuses a call of a tool that comes back without its signature. An agent has the same tools in every call. The last call of a turn may use none.
- **Settings:** `max_output_tokens`, `seed`, and `effort`, which is Google's thinking level. Gemini 3 and Gemini 4 Carbon take an effort up to `high` (Gemini 3 Pro only `low` and `high`), the other Gemini 4 models up to `xhigh`. Gemini 2.5 takes none.
  Gemini 3.1 and earlier take a `temperature`. Later models ignore it without saying so, so a design that sets one is refused, with the reason. So is `max` as an effort, or a `route`.
- **Cost** is counted from Google's token counts at the prices listed on the machine, so it is marked as an estimate. Thinking counts as output. From 2027-01-12 it includes what Gemini 4 may write to its cache (`gateway.md`).
- **Long answers.** One call returns at most 65,536 tokens, and with Gemini 4 Carbon 32,768. So list no more than that as `max_output`. An answer that Google would continue counts as cut off.
- An answer that Google's filters stop is recorded as declined, and the swarm goes on. A call of a tool that was cut off, or that Google could not read, is not carried out.
- Tested against a stand-in that checks conversations as described above. No real model has been called.

**Pages used, read on 2026-12-19**, for `generateContent`: [the API](https://ai.google.dev/api/generate-content), [thinking](https://aistudio.google.com/docs/thinking?generate-content=true),
[thought signatures](https://aistudio.google.com/docs/thought-signatures?generate-content=true), [function calling](https://aistudio.google.com/docs/function-calling?generate-content=true),
what's new in [Gemini 3.6](https://aistudio.google.com/docs/whats-new-gemini-3.6?generate-content=true), [Gemini 4 Carbon](https://aistudio.google.com/docs/whats-new-gemini-4-carbon?generate-content=true) and [Neon](https://aistudio.google.com/docs/whats-new-gemini-4-neon?generate-content=true),
[caching](https://ai.google.dev/gemini-api/docs/caching) and [prices](https://ai.google.dev/gemini-api/docs/pricing).

## Models of Anthropic
`swint.swarm` calls them through the gateway in Anthropic's own format, not in its OpenAI-compatible one, which Anthropic describes as a way to test and compare.
- **A conversation only grows.** Their newer models check that the system prompt, the tools and every earlier message are still what they were when a thinking block was written. So these blocks go back unchanged, and an agent has the same tools in every call. One that finishes in the first round
  is told that it can't yet, and the last call of a turn may use no tool.
- **Settings:** `effort` and `max_output_tokens`. A design with `temperature`, `seed` or a `route` is refused with the reason, as the API takes none of them.
- **Cost** is counted from the tokens at the prices listed on the machine, so it is marked as an estimate. Prompt caching is not used yet. For long conversations it would lower the price of what is read again, but what the gateway sets aside for such a call doubles.
- An answer that the provider declines is recorded as that, and the swarm goes on. Half a call of a tool, cut off at the limit, is not carried out.
- Tested against a stand-in that checks conversations as described above. No real model has been called.
