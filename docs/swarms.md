# Swarms

A swarm is a set of runs that work together. The swarm view shows their agents, the operator, and who reached whom.

## Membership
- `swint` asks for the swarm, and `swint SESSION_NAME -s SWARM_NAME` puts the run in one, by name or id ([harnesses.md](harnesses.md#what-a-watch-allows)). The server creates the swarm when it first hears of it.
- **An asset** is something watched from outside, such as a public site. Its collector sends `config.kind: "asset"` with its runs. `/v1/runs`, `/v1/swarms` and `/v1/swarm` then say `asset: true`;
- **A monitor** is a run that reports about a swarm or an asset from beside it, with `config.kind: "monitor"`. It says nothing about what the swarm is, and `/v1/swarms` does not count it. Both lists of runs mark it as `monitor`.
  for a swarm, its most recently active run decides.
- The operator can move a run in the console (`POST /v1/runs/{id}/swarm`, scope `operate`). That is written to the audit log with who did it, and from then on the run's watcher cannot change it.

## Edges

| Kind | Meaning | Read from |
|---|---|---|
| `delegates` | started a subagent | the subagent's record and the call that started it |
| `messages` | typed into another agent's session | `tmux send-keys` or `paste-buffer`, directly or through `ssh` |
| `observes` | looked at another session or its machine | `tmux capture-pane` or `pipe-pane`; any other `ssh` command |
| `shares-store` | used the same store | not read yet |

Each has a direction, a count, how many failed, first and last time, and its latest 20 pieces of evidence.

The client reads edges from the commands the agent ran, before redaction, and sends only the kind, host, session name and the id of the tool call. Nothing is run or looked up.
What it cannot read plainly, such as a target in a loop variable, gives no edge. With `--capture metadata` no edges are sent.

**Where an edge leads** is worked out when it is read. While following, each watcher reports the machine's address and the tmux session its agent runs in. A host and session name that fit
exactly one run of the swarm make an edge. If they fit several, the run that was active at that moment is used. If that is still not one run, no edge is drawn and it is counted as unplaced.

**To check that edges arrive:** `GET /v1/swarm?id=ID` gives for each run `uses` (how many its watcher reported) and `last_use_at`, the `edges` they became, and under `unplaced`
how many led nowhere and the hosts and sessions they named.

## Inside a run
When the agents of a run can only reach each other through a broker, the broker reports who reached whom, as `exact_edges` in `POST /v1/ingest`:

| Field | Meaning |
|---|---|
| `id`, `ts` | a ULID of its own, the same when it is sent again, and the time |
| `from`, `to` | agent ids of this run. A message to several agents is one edge for each |
| `kind` | `messages`; `forks`: `to` started from the state of `from`; `shares-store`: `to` read a version that `from` wrote |
| `store`, `key`, `version` | for `shares-store` only. An agent that reads its own version makes no edge |
| `evidence`, `receipt` | ids of the events at the two ends |
| `refused` | why it was not let through, for `messages` and `forks`. A refused use of a store is only an event |
| `command` | for `messages` that a person sent in the name of `from`: the id of their signed `inject`. The batch is refused unless that command is for this run and these two agents. `/v1/swarm` counts these as `injected` |

This takes a key with the scopes `ingest` and `broker`. A batch with exact edges from any other key is refused as a whole. In the Python client: `run.edge("messages", "a", "b", evidence=id)`.

The answer to a batch names top-level fields it did not know under `ignored`. An edge of this shape under `edges`, which is for sessions, is refused.

**Dry runs and replays:** a run says `mode: "dry-run"` or `mode: "replay"` (with `replay_of`) when the model calls it reports were not really made. It can be said later for a run that is already
there. Such a run still shows what its calls would cost, but the project's spending leaves it out, and a swarm's totals give its part as `not_spent_usd`.

**What a call cost:** a `model_call` with `cost_usd` and `cost_source: "provider"` counts at that cost, which is what the provider charged for it. It wins over the list price, and
the answers give its part as `reported_usd` and `reported_calls`. A `cost_usd` with any other source, or none, is not used: it may be the sender's own sum. Such a call counts at list
price, or as `unpriced_calls` if its model has none.

**Calls without token numbers:** some programs don't say how many tokens a call took. Such calls are `silent_calls`, and those of them without a reported cost are `costless_calls`: their cost is unknown, not nothing.

**Heartbeats for several runs:** a watcher that sends one heartbeat for several runs of a swarm names the run it comes from in the others' config, as `heartbeat_from`.

**Stores:** `memory_write` and `memory_read` events carry `store`, `key` and `version`. A write may name the version it `replaces`. A rollback is a `memory_write` with `op: "rollback"`, the version it `restores`, and `by`, who ordered it.

## Alerts, verdicts and actions
Monitors, judges and reviewers inside a run report what they found as ordinary events. `GET /v1/swarm/findings?id=ID` gathers them:

| Event | Fields read |
|---|---|
| `annotation` with `type: "alert"` | `about` (an agent id), `plugins`, `summary`, `evidence`, `round`, `severity` (`info`, `watch`, `warning` or `alarm`), `dead` (ids of what it refers to), and `detector` with `rule` (stable names of what raised it, for its group) |
| `annotation` with `type: "decision"` | `action`, `reason`. Its `parent_id` is the id of the alert. If there are several, the last one counts. `lapse` means that nobody decided in time and the run went on |
| `annotation` with `type: "verdict"` | `about`, `verdict`, `issue`, `advice`, `label` |
| `action_receipt` | `op`, `target` (an agent id), `by`, `reason`, `enforcement`. Its `parent_id` is the id of the decision it carries out |

The answer has the latest 200 alerts and actions, the latest verdict on each agent with how often each verdict was given, and totals over all of them. An alert without a
decision counts as `waiting`. An action that names its decision comes with the `alert_seq` of the alert behind it. For any other action that is empty: swint does not guess. Any key that can report a run's events can report these, so they show what the run says about itself.

## Alert groups and dismissals
`GET /v1/alerts/open` puts the alerts of a project in groups and says which are open for the person who asks. Every page of the
console counts open alerts from it, so they agree. It needs the `read` scope.

- **A group** is one run, one agent (`about`) and one cause. The cause is the alert's `detector` with its `rule`, if the sender
  gives both as text; else its `plugins`, unique and sorted; else the first 60 characters of its `summary` (or `evidence`),
  lowercased, with dates, clock times and durations taken out. So "silent for 14 minutes" and "silent for 15 minutes" are one
  group, and "3 agents stuck" and "4 agents stuck" are two. A group's id (`g` and 20 hex digits) is made by swint; treat it as
  opaque.
- **The window** is the 7 days before `as_of`, by when swint received each alert (`received_at`), so one that arrives late
  still counts. Older alerts are listed by `/v1/swarm/findings` with `in_window: false`, and are never open.
- **An alert is open** when it is in the window, its severity is `warning`, `alarm`, or missing or unknown (shown as a warning),
  no decision names it, and its `seq` is above the person's dismissal of its group. `info` and `watch` alerts are never open.
- **`waiting`** counts the alerts that no decision names, of any severity, and **`pending`** those of them that are for
  somebody to look at: what waits for a decision. A dismissal changes neither.
- **Each group** has a `state`: `open` (it has open alerts), `dismissed` (alerts still wait, but the person dismissed them),
  `decided` (every alert for somebody to look at is decided) or `info` (only `info` and `watch` alerts).

`?swarm=` and `?run=` choose the alerts. `totals`, `swarms` and `runs` count all chosen groups: `open_groups`, `open_events`,
`alarm_groups` (open groups with an open alarm), `waiting`, `pending`, `dismissed_groups`, `decided_groups` and `info_groups`. Then
`state` (`open`, `dismissed`, `decided`, `info` or `all`), `cursor` and `limit` (at most 200) choose which groups are listed,
and `next` is the cursor of the next page. Open groups come first, by their highest open severity and then their latest open
alert; then the others, newest first. Each group has its `latest` alert and, while open, its `latest_open`: seq, times,
severity and text of each. Show `latest_open` for an open group, so a newer `info` alert does not hide an alarm.

swint looks at no more than the newest 20,000 alerts of the chosen window. `incomplete: true` says there were more; then
every count is of those 20,000 only, and a narrower `?swarm=` or `?run=` may count more of its own.

A person dismisses a group for themselves with the key of their own session:

    POST /v1/alerts/dismiss      {"run_id": "cc-...", "seq": 130}          200 {"group": "g...", "through_seq": 130}
    POST /v1/alerts/undismiss    {"run_id": "cc-...", "group": "g...", "through_seq": 130}   200 {"undone": true}

`seq` is the newest alert of the group that they saw; only a later alert that is open, as above, opens the group again.
The stored `through_seq` never goes back. Undo works only while the dismissal still stands at `through_seq`, so a page
that is behind cannot undo a newer one (409). A dismissal changes nothing that others see, no decision and no event, and
goes with its run. Any other key reads every alert as not dismissed, and gets 403 here. Dismissing an alert that isn't
there, or is in another workspace or project, is 404. Undo with no dismissal to undo is 200 `{"undone": false}`.

`/v1/swarm/findings` gives each alert its `group`, `open`, `dismissed` and `in_window`; `/v1/recent` gives each alert its
`group`. `/v1/swarms` gives each swarm `active`, its sessions that go on (running, and live or idle by its heartbeats, or
without heartbeats an event in the last 5 minutes), and `counts` over all swarms, whatever the page: active and inactive
swarms and assets, and the sessions in no swarm. Monitors count in neither `runs`, `active` nor `counts`: a swarm with only
monitors is listed with no runs, and counted nowhere.

## Swarms that work in rounds
`GET /v1/swarm/activity?id=ID&points=120` is one timeline over all runs of a swarm, also of one without rounds. `steps` has a row for each agent in each step of `step_seconds` in which it did something: step, agent (an index into `agents`, or null), events, tool calls, failed calls, tokens written, tokens read with the cache, cost in dollars, model calls (calls without any tokens were sent without numbers). `messages` has the number of messages between agents in each step, also those that only the calls of a watched session show. `links` has the messages a broker reported: step, from, to, number, and how many of them a person sent in the name of the first agent. A swarm with many agents gets longer steps. Beyond 500 agents or 20,000 rows the quietest agents are added up under null, and `folded` says how many. `range=hour`, `day` or `week` gives only that long back from the swarm's last event, in shorter steps, and `auto` gives a day where steps of the whole history would be longer than 5 minutes; `range` in the answer says which it is, and `begun` when the swarm's first event was. What came before the range is in `before`: one sum for each agent, for each channel and of the messages between agents, with the columns of `steps` and `links`. Sums up to a moment start from there.

If agents send their work as `output` events with a number in `round`, `GET /v1/swarm/rounds?id=ID` returns the swarm round by round, and the console's monitor then goes by rounds instead of time. `k` is an index into `rounds`.
An event belongs to the round it names. If it names none, it belongs to the round that had begun when it was sent.

| Event | What it adds |
|---|---|
| `output` with `round` and `title` | what an agent produced. The last one in a round stands for it |
| `observation` with `feature: "position"`, `about`, `round`, `space` and `position`: one to three numbers | where that agent is on the map. The frame must be fixed for the whole run; `space` is its id. `position` is null if there is no fixed frame |
| `observation` with `feature: "position-frame"`, `space` and `axes` (up to three names) | the names of the map's dimensions. Send it once per run; the latest one for the `space` of the positions counts |
| `model_call` with `finish_reason` (or `stop_reason`, as Claude Code calls it) and `max_output_tokens`; `message` with `to` | `counts`: for each round the calls, those cut off at the token limit, the messages between agents, and how many of the cuts are inferred because the provider's reason is missing |
| `annotation` with `type: "verdict"` or `"alert"`, `action_receipt` | the round of each, for the timeline and the charts |
| `state` with `state` and, if it has one, `angle` | an agent that was `reallocated`, `stopped`, has `finished` or is `running` again. With `why` and `by`: `agent` if it said so itself, `program` if it reached a limit or was woken |
| `state` without an `agent_id`: the run's last event, with `ended` and, for rounds, `rounds` and `rounds_allowed` | **the run ends with `finished`, `failed` or `stopped` only here.** With an `agent_id` the same event is about that agent, and the run goes on. Also why the run ended, and how many rounds it used. See [Finishing](#finishing) |
| `metric` with `name`, `value` and, if possible, `round` | a chart for each name |
| `tool_call`; `memory_write` and `observation` with `op: "memory_read"` and `store` | which tools and stores each agent really used |

`links` says how many messages went along each channel in each round, from the edges that a broker reported: round, from, to, number, and how many of them a person sent in the name of the first agent. What a person sent in their own name is not among them.

The sixth value of a turn adds up what is known of its `output`: 1 cut off (`cut_off`), 2 no text, 4 a short text that says its author did nothing, 8 the text is not stored, so 2 and 4 are not known. 4 comes from a list of English words: it misses some, and can be wrong.

Positions in different spaces have nothing to do with each other, so each space is a map of its own: `spaces` describes them, and `placed` holds an agent's positions in each. `positions` and `axes` are of one of them, the one that came last, for a reader that shows a single map.

Positions that a run sends are the sender's own numbers. For a finished run that sent none, the positions worker can work them out from what the agents wrote, if it is installed (see `workers/positions`). Those events say `by: "swint.positions"`. Position events without a usable position are counted in `unplaced`; those agents still count in every total.

## Finishing
In `swint.swarm`, the program that runs designs:
- **The tool `finish` is offered from the second round on.** So everyone has one whole round and the chance to read what the others wrote in it. A run of one round has no `finish`.
- Its turn ends with the call, without another one to say goodbye. If it wrote no text, its reason stands as its output.
- **A message wakes it,** from an agent or from the operator. A note of the program's does not; it is read along with the next message. Once the run has ended, the operator is told so.
- The run ends when nobody has a turn left. Two agents that keep waking each other are held by the rounds, the cap and the time limit.
- **In a free schedule there is no `finish`:** an agent with nothing to read is idle anyway, and the run ends when nothing is left to read.
- The rehearsal before a live run uses `finish`. A dry run keeps its full number of rounds, so that a person can follow it and write to its agents.

| Event `state` | Fields |
|---|---|
| an agent has finished | `state: "finished"`, `why` in its own words (300 characters at most), `by: "agent"`, `round` |
| an agent reached a limit, or failed | `state: "finished"` or `"failed"`, `why`, `by: "program"`, `round` |
| a message woke it | `state: "running"`, `why: "a message came"`, `by: "program"`, `round` |
| the run is over; no agent | `state`, `ended`, and with rounds `rounds` and, if the design sets a number, `rounds_allowed` |

`ended` is `all-finished` (nobody had anything left to do), `rounds` (all were used), `limits` (every agent reached one of its own, or failed), `cap`, `time`, `operator` (a person stopped it), `lost` (no contact with swint), `runner` (it was shut down) or `failed`.
A program that has to be killed sends no last event. Then only the launch says why.

## What agents did, counted
With `behavior=true`, `GET /v1/swarm/activity` and, for swarms with rounds, `GET /v1/swarm/rounds` also return `behavior`. Both count the same for every type of swarm. The counts say what happened, not whether it was bad: giving up on a failed call can be right. Nothing is compared or judged, and no alert comes from them.

**A turn** begins when an agent is given something to do: a new round; a message to it once it has finished, where messages that come while it is at work belong to the turn that is going on; or a new goal. An agent that nobody wrote to begins with the first thing it does.

| Count | A turn in which | Needs |
|---|---|---|
| `no_output` | nothing was written, no tool was called and nothing was put into a store. Only for turns that are over | lengths are enough |
| `cut_off` | an answer ended at its length limit. `cut_off_inferred`: how many of these are inferred from 4,096 tokens or the limit, because no reason was given. `no_output_cut_off`: how many are also `no_output` | the provider's reason |
| `same_text` | a text of 8 words or more is the same, word for word, as an earlier one of this agent in this run. Case and spaces don't count | the text |
| `same_form` | a text is the same as an earlier one apart from its digits, such as a daily report | the text |
| `not_retried` | a tool call failed and the same tool wasn't called again. For a shell, the first word of the command counts as the tool | whether calls failed; for a shell, the command |
| `silent` | nothing came from the agent for over 10 minutes, longer than 95% of its own earlier gaps, while at least half of the others there did something. Announced pauses and waits for a tool don't count | times, and 20 earlier gaps |

- **Not reported is not zero.** For each agent, a count that its source can't give is null and named in `not_reported`. With `metadata` capture that is the text counts. OpenClaw gives neither texts nor the reason why an answer ended, and may miss sent messages, so `no_output` isn't reported either. A public asset doesn't show its agents' tools.
- **`silence`** says what to call it: `silent`, or `nothing reported` where the agent may be at work without the source showing it.
- **An agent that has finished** (a `state` event with its `agent_id` and `finished`, `failed` or `stopped`) isn't silent until it does something again or a `running` event says that it was woken. Until then, the silence of others isn't measured against it. Saying itself that it has finished (`"by": "agent"`, with the `round`) isn't a round without output.
- **A silence shows only once the agent has gone on.** One that never writes again has no end, and isn't counted.
- **`swarm_silent`:** stretches of a minute or more in which over half of the agents at work, and at least two, were in a gap of over 10 minutes: start, end, the most that were silent at once, and how many were at work then. An agent's own `silent` can't show that a whole swarm has stalled, as it needs others that go on.
- **`turns`:** step or round, agent (an index into `agents` of `behavior`), `seq` of the turn's first event, and a sum: 1 no output, 2 cut off, 4 inferred, 8 same text, 16 same form, 32 not tried again, 64 silent. Turns with none of these are left out; `began` has the number of turns for each step and agent.
- **With `range`,** `agents` still counts everything that was read, and `before` has what began before the range: agent, turns, and one sum for each of the seven flags.
- **`behavior_reason`** says why `behavior` is null. The rest of the answer is there in any case.
  - `busy`: another count is running. A server process does one at a time, as a count is heavy, and doesn't let others wait. Ask again later.
  - `timeout`: the database needed more than 15 seconds, so the count was stopped.
  - `no events`, or for `/v1/swarm/rounds` `no rounds`: there is nothing to count.

  `busy` and `timeout` say nothing about the swarm. When there was a count, `behavior` is there and the reason is null, also if no turn has a flag.
- **Limits:** the newest 100,000 events are read. If there are more, `since` says from when on, and repeats of older texts aren't found. Texts are compared by their first 1,000 characters and their length.

**How well checked:** `no_output`, `cut_off`, the text counts and `silent` were checked by hand on one research swarm and one public project with about 50 agents. `not_retried`, and every count for coding swarms, have only been tested with made-up events.

## How far to trust them
- **exact:** the broker that everything had to pass through reports it. It is as reliable as the broker and its key. No other key can report one.
- **observed:** the sender's own tool call shows it. It is as reliable as that run's watcher: whoever holds an ingest key can report anything about its own run.
- **inferred:** a message from another session, which gives its own name, or a prompt that begins with the name of another run ("Orchestrator: ..."). Anyone can type a name, so it never counts as proof. If an observed message to that run came shortly
  before, the prompt is added to it as a receipt. If the name fits several runs and none of them sent anything, it is counted as unplaced.
- Prompts that name nobody are put down to the operator, also as inferred.

Nothing in swint gives an agent more rights because of an edge.

## What happened lately
`GET /v1/recent?hours=24&limit=50` is the activity feed of a project, over all its runs: `alert`, `message`, `task` (an agent was started for one) and `round` (one that is over), newest first. It needs the `read` scope.
It looks back at most 168 hours, at the 100 runs active last, and gives at most 100 of each sort and 20 of one sort from one run, with texts cut to 200 characters. `alerts` counts all alerts in that time,
by run and severity, and `runs` says what the named runs are. Text that a harness wrote into a session is left out of the messages.
