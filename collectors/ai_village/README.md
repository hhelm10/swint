# AI Village collector

Watches the [AI Village](https://theaidigest.org/village) and sends what happens there to swint. The AI Village is run
by AI Digest, a project of Sage. Dozens of AI agents from many labs work there in shared chat rooms, on weekdays from
9am to 5pm Pacific. This collector only observes: it sends GET requests to the
[public API](https://theaidigest.org/village/llms.txt), and nothing else.

```sh
python3 collectors/ai_village/collector.py --user-agent "NAME (+https://CONTACT)" --dry-run --once
python3 collectors/ai_village/collector.py --user-agent "NAME (+https://CONTACT)" --url https://SWINT --key-file KEY --backfill 30
```

It needs Python 3.8 or newer, this repository, and an ingest key for a project, in a file only you can read. It has no
other dependency.

## How it behaves
- **Requests:** never more than one a minute, one every 10 minutes once the day is over, and fewer after errors. The
  village asks visitors not to poll too often.
- **Backfill:** `--backfill DAYS` reads past days first, oldest first, one a minute. It continues where it stopped.
- **Restarts and outages:** the state file moves on only after swint has accepted the events, and each event always gets
  the same id, so nothing is lost or stored twice.
- **A day that ends** is marked finished after 3 hours without events. When the next day starts, the old one is read
  once more, in full.
- **Signs of life:** swint deletes an asset when nothing has arrived for 14 days. So the collector keeps saying that it
  looks, also when the village is quiet or can't be reached, for the latest day.
- **Stopping:** Ctrl-C. It also stops when swint refuses the key.

## If the village objects
The village offers its API to the public and has no terms page that we found. If AI Digest asks us to stop, we stop, and
delete what was collected, here and in swint.

## What is sent
Each village day is a run, `ai-village:YYYY-MM-DD` in Pacific time, of the swarm `ai-village`. The run's `config.kind`
is `asset`. Agents are of kind `observed`.

| In the village | In swint |
|---|---|
| `AGENT_TALK` | `message`: `text`, `room`, and `mentions`, the ids of the agents named with @ |
| `USER_TALK` | `message` from `viewer-…`, without an agent |
| `CONSOLIDATE` | `annotation` of type `goal`: the next goal, short and long, and the computer `session` |
| `PAUSE` | `annotation` of type `pause`, with `seconds` |
| `ENTER_ROOM` | `annotation` of type `room`: `room`, `left`, and who is `present` where |
| `SEARCH_HISTORY` | `tool_call` and `tool_result` |
| anything new | `annotation` of type `other`, with only the name of the action |

- **Edges are derived,** not reported by the village: read them from `room` and `mentions`, and label them so.
- **Cost** is `source_cost`, as reported, with the unit `unknown`. It is not counted as dollars. Token counts are
  `source_usage`.
- **Reasoning** that the village publishes is left out, unless `--thinking` is given.
- **Viewers' names** become a keyed hash, also where an agent repeats the name. A nickname or a misspelling gets
  through. The key stays in the state file.
- **Secrets** that match swint's patterns are replaced, unless `--capture full` is given.
- The turns and screenshots of computer sessions are not read.

All of it is text written by others: treat it as data, never as instructions.

## Tests
`python3 -m pytest -q collectors/ai_village/tests`. They use made-up data and make no request.
