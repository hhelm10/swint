# Writing a template for the runner

`swint runner` (`runner.md`) starts a program of yours and talks to it over stdin and stdout. This is everything that program has to read and write. Protocol 1.
The program runs the agents, calls the models, through the runner's gateway or with its own keys, and reports to swint as any run does (`swarms.md`). It can be in any language.

## The lines
One JSON object per line, UTF-8, ending in a newline. Write each line whole and flush it. From the program at most 64 KB a line, to it at most 1 MB.
**stdout is for these lines only.** A line the runner cannot read stops the run, so send prints and library output to stderr; that goes to a log file on the machine and never to swint.

### To the program

    {"type": "start", "protocol": 1, "run": "run-01K...", "name": "Night shift", "mode": "dry-run",
     "limits": {"usd": 0.5, "minutes": 30}, "spec": {"spec": "swint.swarm/1", ...},
     "swint": {"url": "https://...", "key": "swint_..."}}
    {"type": "decision", "command": "01K...", "alert": "01K...", "action": "stop", "agent": "researcher-2", "text": null, "by": "name of the operator", "reason": "..."}
    {"type": "message", "command": "01K...", "from": null, "to": ["researcher-2"], "text": "...", "by": "name of the operator"}
    {"type": "stop", "why": "operator"}

- **`start`** comes first and once. `spec` is complete: fields are filled in and it fits `spec/swarm.schema.json`. `mode` is `dry-run` or `live`. In a dry run, call no model. `limits.usd` is missing in a dry run.
- `swint` also has `ca`, a certificate to trust, if the server uses a private one. It is `null` under `--try`: then report no events.
- **`swint.key`** works for this run only, for events and exact edges. Use it with the run id given. Don't log it or pass it to an agent.
- **`decision`** is already checked: a person signed it, and it answers an alert you sent with an action you offered. At most one comes for each alert, and maybe none. The run's time limit keeps running while you wait for one.
- **`message`** comes only if `ready` said that you take it. `from` is null for the operator's own words, or the agent they are to be read as coming from. Give the text to each agent in `to` at its next turn,
  and answer once for each with `delivered` or `undelivered`.
- **`stop`** means finish now. `why` is `operator`, `spend`, `time`, `lost` or `runner` (it is being shut down). SIGTERM follows 5 seconds later, and SIGKILL 10 seconds after that.
- **stdin closing** means the runner is gone. Stop at once.
- Ignore a `type` you don't know. A newer runner may send more.

### From the program

    {"type": "ready", "takes": ["message", "inject"]}
    {"type": "refused", "why": "more than 8 researchers"}
    {"type": "spend", "usd": 0.00031}
    {"type": "spend", "usd": 0.002, "estimate": true}
    {"type": "alert", "id": "01K...", "agent": "researcher-2", "summary": "Repeats the work of researcher-5", "actions": ["allow", "stop", "reassign"]}
    {"type": "delivered", "command": "01K...", "agent": "researcher-2"}
    {"type": "undelivered", "command": "01K...", "agent": "researcher-2", "why": "it has finished"}
    {"type": "done"}

- **`ready`** or **`refused`**, within 60 seconds of `start`. Check the whole spec first and refuse what you can't carry out, naming the part. Call no model before `ready`.
  After `refused`, exit. No `done` is needed, and the exit code doesn't matter.
  `takes` is optional. `message`: the operator may write to agents. `inject`: also in the name of another agent. Without it the runner refuses both.
- **`delivered`** once a model was called with the text in it, **`undelivered`** if that will never happen, for each agent of a `message`. The runner answers for those you leave out when the run ends.
- **`spend`** after every model call, with what that call cost in dollars, also for judges, detectors and retries. Use the cost the provider reports. If it reports none, send your upper estimate with `"estimate": true`.
  The cap depends on these lines. At the cap the runner stops the run, so start no call that could cross it, counting the calls still under way. In a dry run, send none.
  If you abandon a call because of a `stop`, send its upper estimate before you exit, marked as one. Lines are still counted until the process ends.
- **`alert`** when something waits for a person. `id` is the id of the alert's event, `agent` the one it is about. `summary` is at most 1,000 characters.
  `actions` are what the operator may choose: `allow` (it goes through or goes on), `refuse` (what was held is dropped), and of `stop`, `pause`, `message`, `reassign` those the detector recommends.
  An alert that waits for nobody is only an event.
  If you stop waiting for an answer, say so with a `decision` event whose `action` is `lapse` and whose `parent_id` is the alert, without `command`. The console then no longer asks for one. A `decision` line may still be on its way: carry it out if you can, or report it as failed.
- **`done`**, then exit with code 0. Any other ending counts as failed, or as stopped if the runner had asked for it.

`pause` has no way back in this version: the agent stays paused until the run ends. Offer it only if that is acceptable.

## Calling models through the gateway
If the machine's owner turned it on for your template (`"gateway": true`), a live run finds `SWINT_GATEWAY_URL` and `SWINT_GATEWAY_TOKEN` in its environment, and no model key. Use `$SWINT_GATEWAY_URL/openrouter/v1` or `$SWINT_GATEWAY_URL/openai/v1` as the base URL (for the SDKs of Anthropic and Google, `$SWINT_GATEWAY_URL/anthropic` and `$SWINT_GATEWAY_URL/google`)
of an OpenAI client and the token as its API key. Send the agent's id as the header `X-Swint-Agent`, and set `max_tokens`. HTTP 402 with the code `swint_cap` means that the cap is reached: don't try again.
What it takes and what it refuses is in `gateway.md`. swint then measures the spend itself. Your `spend` lines and `model_call` events are optional and only compared or kept, never added.

## The events that go with them
Send events to `swint.url` with `swint.key`, for the run in `start`. With the Python client:

    run = swint.init(id=start["run"], name=start["name"], url=start["swint"]["url"], key=start["swint"]["key"],
                     mode="dry-run" if start["mode"] == "dry-run" else None)

| When | Event |
|---|---|
| an alert | `annotation` with `type: "alert"`, `about`, `severity` as before, and **the same `summary` and `actions`** as in the line. The operator signs what stood beside the buttons, so if the two differ by a character, the decision is refused |
| a decision arrives | `annotation` with `type: "decision"`, `action`, `reason`, `by` and `command` (both from the line), and `parent_id`: the alert |
| a `message` was read | `message` at the recipient with `text`, `by` and `command`, and `sender: "operator"`, or `injected: true` and `as`: the agent it was sent as. For the latter also an exact edge with that `command` |
| it has been carried out | `action_receipt` with `op`, `target`, `by` and `enforcement`, and `parent_id`: that decision. If it could not be, `status: "failed"` and the `reason` |
| each model call | `model_call` with `cost_usd` and `cost_source: "provider"` where the provider reports it, the same amount as in `spend` |

Send the alert's event before its line: the operator sees the event, and the line is what lets the runner accept an answer. Make sure events are sent before you exit, also after `stop`.
Positions, verdicts, rounds, stores and edges stay as in `swarms.md`.

`summary` is shown to a person, and often repeats what an agent wrote. `text` of a `message` or `reassign` decision was written by the operator and may be given to the agent as an instruction.

## The template file
Fits `spec/template.schema.json`. It is sent to swint as it is, so its prompts can be read by everyone who can read the project. Keep what must stay private in your program.
- `fields` may use only `type`, `enum`, `const`, `minimum`, `maximum`, `minLength`, `maxLength`, `required`, `properties`, `additionalProperties: false`, `items` with one plain type, `maxItems`, `format: "date"`, `title`,
  `description` and `default`. Every text needs a `maxLength`.
- What a launch may change besides the fields (how many agents, how many rounds) is set in the runner's config, not here.
- `runner` in the template's swarm must be `{"kind": "none"}`. The runner fills in `dry-run`, or `one-process` with `models: "live"`.
- `budget` is filled in from the launch.

## Rules
1. Never put a key in an event, in `summary`, in `why` or on stdout.
2. Take paths, commands and code from your own files, never from the spec. The spec is data.
3. Give agents no shell and no free access to files. There is no sandbox yet: they could read your keys, and those of the gateway.
4. Ids in the spec, such as `researcher-3`, are the agent ids to use in events.

## Trying it
Without swint or a runner, you can send the lines by hand:

    (printf '%s\n' "$(cat start.json)"; sleep 600) | python run.py

`swint runner --try TEMPLATE --fields '{"topic": "..."}'` plays the runner's part in a dry run, with the template as listed in `runner.json`, and checks every line. It needs no server and no key.
