# Swarm spec
The saved form of the console's New swarm flow. The console writes it, a runner reads it, and a person can read it too.

- `spec/swarm.schema.json`: a swarm. `spec/template.schema.json`: what a swarm can start from.
- `spec/examples/`: a 40-agent search, the template behind it, and two coding agents.
- `spec/test_spec.py`: checks that every example is accepted and that broken specs are refused. `pip install -r spec/requirements-dev.txt`, then `python -m pytest -q spec`.

## Rules
1. **By id.** Models, connections, sources, harnesses, plugins and templates are named by their id in the typed catalogue. An unknown id is refused when the spec is saved.
2. **No secrets.** A spec names a connection or a variable, never a value. The console shows a hint of a secret at most.
3. **Core fields are what every swarm has.** A corpus cut-off, a held-out set, a referee or probes are template fields, sources or plugin settings.
4. **Versions.** Saving makes a new version with a hash, and a run records the one it used.
5. **Nothing is dropped silently.** A runner that cannot carry out a part of a spec refuses it and says which part.

## The flow and what each step saves
| Step | Saves |
|---|---|
| Template | `from`, `fields` |
| Agents and keys | `task`, and `types`: id, role, `n`, model and the connection it needs |
| Configure | on each type: harness, prompt, its own `task`, files, tools, permissions, limits, variables, output, what the operator may do |
| Sources | `sources`, `stores`, and on each type its `grants` and `stores` |
| Topology | `topology` |
| Review | `name`, `about`, `schedule`, `budget`, `gate`, `plugins`, `runner` |

Adding an agent, granting a source and creating a store are flows of their own. Each saves a new version of the same spec.

## What the fields mean
- **Agents** are `n` of a type, named `researcher-1` to `researcher-40`, or just `lead` when `n` is 1. They start identical, except for what `agents` changes on one of them.
- **Task** is what to do, the prompt is who the agent is and how it works. Each agent gets the swarm's `task` and then its type's as its first message, so one design can be launched again with another task.
- **Topology** is made of undirected pairs. The broker turns it into its access list: for each pair, either may write to the other, and everything else is refused.
  With `custom`, the pairs from `types` are made first, then each pair in `flip` is added, or removed if it was there.
- **Grants** give one scope per source. No entry means no access. A referee is a source of a model kind that agents may call.
- **Stores** keep every version. Members have `r` or `rw`. Only the operator or the gate can roll one back.
- **Operator** lists what the operator may do to agents of a type: `stop`, `pause` (and go on), `message`, `inject` (send a message as or to one of them, in the name of another agent), `approve` what they ask to do, `reassign` to another direction, and `cut`, which closes all their channels while they go on working.
  No detector may recommend or apply `cut`, and a model reviewer can only choose among what was recommended, so cutting an agent off is always a person's decision.
- **Schedule** says when agents act: `free` or `rounds`. Without a number of rounds the run goes on until the `budget` is spent, so it must have one.
- **Budget** is for the whole swarm, and `limits` for one agent. The first to be reached counts. Calls made by plugins and by a model reviewer count too.
- **Plugins** run beside the agents: a `detector` flags, a `judge` gives a verdict on outputs and may tell the agents at their next turn, a `featurizer` turns what it reads into values that others can read.
  A judge is run by the runner; a source of a model kind is something agents call themselves. Which is meant has to be chosen.
  Each declares its `inputs`, and the spec repeats them so that the operator sees and approves them. They must be within what the plugin's manifest asks for, and it is given nothing else. If it calls a model, that is named here too.
- **Tick** is when a plugin runs: each round, each event, every so many minutes or outputs. Left out, the manifest's own. At a tick it sees the latest value of each live agent with the time of that value.
- **Gate:** it acts only on detectors that say what they hold. `operation`: the message, store write or tool call that was flagged. `next-turn`: the flagged agent's next turn.

  | | `observe` | `review` | `enforce` |
  |---|---|---|---|
  | `operation` | goes through | waits for the reviewer | is refused |
  | `next-turn` | goes on | the agent pauses until the reviewer decides | what the detector `applies`, stop or pause, is carried out |

  If such a detector fails, what it should have judged is treated as flagged. Messages and reassignments are never applied without a reviewer: their text or target would come from what agents wrote.
- **No answer in time** (`wait_minutes`, in `review`): an operation is refused, and an agent paused by a detector that `applies` something stays paused. A detector that only `recommends` holds nothing back for good: its alert **lapses**, the agent goes on,
  and a decision with the action `lapse` says that nobody stepped in. Nothing was approved by that.
- **Reviewer:** a person, or a model the operator chose. What a model decided is marked so wherever it is shown. A person can overrule it afterwards, except for what has already gone through: a message that was read cannot be taken back.
  If the model fails or gives no clear answer, a person decides. It reads text from agents that may try to steer it, so it can only let through, refuse, or choose among what the detector `recommends`.
- **Runner:** `none` is saved only. `dry-run` uses scripted agents and calls no model. With `dry_turn_seconds`, up to 10, each of their turns takes that long, so that a person can follow and step in. `one-process` and `sandbox` need `models`: `live`, or `cache-only` with a recording.
  With `cache-only`, a call that is not in the recording stops the run, and nothing is sent to a provider. Runs that are not live say so on the run, its events and every screen, and their cost is not counted as spending.

**Template fields** are used in two ways, filled in once when a run starts: `{{name}}` in a task, prompt or file, and `{"$field": "name"}` as a whole value in a source's `ref` or a plugin's `settings`. A value that contains `{{` is not read again.

## Checked beyond the schema
The schema checks the shape. Saving also checks that:
- ids are unique, also after types become agents (`a` with `n` 2 and a type called `a-1` clash);
- every grant, store, pair and agent named exists, and no agent is paired with itself;
- scopes, `ref`, harness, permissions and model fit their catalogue entries, and the harness can drive that provider;
- `fields` meet the template's schema, `settings` the plugin's, and every `$field` and `{{name}}` is defined;
- plugins that read each other do not form a circle, a plugin whose manifest compares agents at one moment has a fitting `tick`, and what a detector `recommends` or `applies` is in each type's `operator` list;
- the runner can hold what the detectors say they hold;
- a URL in a `ref` carries no user name or password;
- there are at most 500 agents. A runner may set a lower limit.

## What a runner reports
A run reports what came of its spec as ordinary events, described in `docs/swarms.md`. These belong to parts of the spec:

| In the spec | Reported as |
|---|---|
| `runner` | the run's `mode`: `dry-run` for a dry run, `replay` with `replay_of` (the run that was recorded) for `cache-only`, and none for `live`. A run that is not live is left out of the project's spending |
| `topology` | `exact_edges` of the kinds `messages` and `forks`, also those that were refused and why. They need a key with the scopes `ingest` and `broker`, which only the broker has |
| `stores` | `memory_write` and `memory_read` with `store`, `key` and `version`; a write names what it `replaces`. A rollback is a write that names the version it `restores` and, in `by`, who ordered it. A read of a version another agent wrote is also an exact edge of the kind `shares-store` |
| a `detector` | `annotation` with `type: "alert"`, `about` and `severity`: `info`, `watch`, `warning` or `alarm` |
| a `judge` | `annotation` with `type: "verdict"`, `about` and `verdict` |
| a `featurizer` that places agents on a map | `observation` with `feature: "position"`, `about`, `round`, `space` and `position`, in a frame fixed for the whole run; and once per run `feature: "position-frame"` with `space` and the names of its `axes` |
| `gate` | `annotation` with `type: "decision"`, whose `parent_id` is the alert, then an `action_receipt` whose `parent_id` is that decision |
| `schedule` by rounds | the number in `round` on each of these and on every `output` |
| `limits`, `budget` | `model_call`; with `cost_usd` and `cost_source: "provider"` where the provider says what it charged |

**Times in a replay** are the original ones if the recording has them. If not, they are made up by a fixed rule, and the run's config says so as `"times": "virtual"`.

**`ref` and `settings` are flat:** a value is text, a number, true or false, or a list of these. Nested settings get joined names, such as `embedding_model`.

## Prices in the catalogue
A price belongs to a model **and the route that serves it**, and carries its source page and date. Where a provider reports what a call really cost, that is used instead.
List prices in US dollars per million tokens, read on 2026-12-18:

| Model | Input | Cached input | Output | Source |
|---|---|---|---|---|
| OpenAI `gpt-4o-mini` | 0.15 | 0.075 | 0.60 | [OpenAI](https://developers.openai.com/api/docs/models/gpt-4o-mini); marked deprecated |
| OpenAI `gpt-4.1-mini` | 0.40 | 0.10 | 1.60 | [OpenAI](https://developers.openai.com/api/docs/models/gpt-4.1-mini); marked deprecated |
| DeepSeek V4.1 Flash, from DeepSeek (`deepseek-flash`), off-peak | 0.15 | 0.003 | 0.60 | [DeepSeek](https://api-docs.deepseek.com/quick_start/pricing) |
| the same, peak: 01:00-04:00 and 06:00-10:00 UTC, Monday to Friday, except Chinese public holidays | 0.30 | 0.006 | 1.20 | the same page |
| DeepSeek V4.1 Flash, from OpenRouter on `wafer/us` | 0.05 | 0.018 | 0.48 | [OpenRouter](https://openrouter.ai/api/v1/models/deepseek/deepseek-v4.1-flash/endpoints) |

OpenRouter listed 31 endpoints for DeepSeek V4.1 Flash, with input from 0.02 to 0.58 and output from 0.20 to 2.40. Without a pinned `route` its price is therefore shown as unknown until the call reports its cost.
