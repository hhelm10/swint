# The swint protocol

It describes version 0.1.0: every section says what the code does. Where the code has a weakness, the text says so in *italics*.

This is the one exact description of what passes between a machine with agents, the swint API and a console. It should be enough to write a
client without our code. The notes in `docs/` say why things are so; where they differ from this text, this text counts.

1. Connecting a machine
2. Keys: what they are, and what the server keeps of them
3. Sending runs, agents, events, edges and heartbeats
4. What is taken out before sending
5. Commands: the signed form, sending, fetching, and every check on the machine
6. What a watch does with a message, a stop, a pause and a resume
7. Receipts
8. Connections between agents
9. Launching a swarm, and stored keys
10. Versions, and what happens with unknown fields
11. What the service can and cannot do

## Words and forms
- **API**: the address given at login, such as `https://themarc.ai/api`. Every call goes over HTTPS with a certificate that is checked, and
  no redirect is followed.
- **Console**: the site where a person signs in. Its address is the API's with a last `/api` replaced by `/console`, and is never taken
  from an answer of the API.
- Bodies are JSON in UTF-8, with `Content-Type: application/json`. `b64u` is base64 with `-` and `_` and without `=` (RFC 4648, section 5).
- Errors have a status and `{"detail": ...}`, which never repeats a key, a code or a secret.
- 429 comes with `Retry-After`, in seconds.

## 1. Connecting a machine

### 1.1 What the terminal makes
| | How | Goes to |
|---|---|---|
| `prefix` | `m` and 16 hex digits, from 8 random bytes | the API |
| `secret` | `b64u` of 32 random bytes | nobody during the login; with each call, as part of the key, afterwards |
| key | `swint_<prefix>_<secret>` | a file that only its user can read |
| `sha256` | SHA-256 of `secret` as ASCII text, in hex | the API |
| `code` | 8 random characters of `23456789ABCDEFGHJKLMNPQRSTUVWXYZ`, as two groups of four with a hyphen | the API, the screen and the page |
| `K` | 16 random bytes | the person's browser, in the link. Never to the API or the console's server |

### 1.2 Asking
    POST /v1/connect
    Authorization: Bearer <the key this machine had before>          only if it had one
    {"machine": "ada-laptop", "user": "ada", "client": "0.1.0",
     "code": "KQXT-7M2P", "prefix": "m0123456789abcdef", "sha256": "<64 hex>", "proof": "<b64u>",
     "runs": ["cc-0123abcd-..."]}

    200 {"expires_in": 300}

- `machine`, `user`: 1 to 64 characters. Control characters and those that change the direction of text are refused.
- `runs`: at most 1,000 ids of runs that this machine sent with the key it had before. Without that key the field is refused.
- `proof`: the terminal's, see 1.6.
- Without a terminal nothing is asked: a watch on a machine that isn't connected stops and says to run `swint`.
- A link is made once for each run of `swint`. When it has run out, the terminal says so and ends; nothing makes a new one but
  running `swint` again.
- An old key that isn't valid any more gives no error, so that nobody learns that from it, and `runs` then count for nothing. A key made for a machine that was removed still
  says which machine this is, and nothing else. So does the one that a login replaced, in case the terminal died before it wrote the new one down.

| Status | When |
|---|---|
| 409 | the prefix or the code is taken: make new ones |
| 422 | a field is missing, unknown or not of its form |
| 429 | more than 10 in a minute from one address (IPv6: from one /64), or 20 from there still wait (IPv6: from one /48) |
| 503 | 1,000 requests are open: try later |

### 1.3 The link
    <console>/connect#<code>.<b64u of K>

What stands after `#` is not sent to any server by a browser. The terminal prints the link alone on its line, so that it can be selected and
clicked also where it wraps:

    Open this link to connect (works once, for 5 minutes):

    https://themarc.ai/console/connect#KQXT-7M2P.AAECAwQFBgcICQoLDA0ODw

It also opens it in a browser where one can open in front of the person: not over SSH, and on macOS, on Windows or with a display. While it
waits, `c` copies the link, and Enter opens it again if a browser opened it. When it has run out, the terminal offers a new one.

To copy, it gives the link to `pbcopy`, `clip.exe`, `wl-copy` or `xclip` on their standard input, never on a command line. Over SSH it asks
the terminal itself (OSC 52), which never answers, so it says only `Sent to your clipboard`. Other programs can read a clipboard, and it may
keep a history. The link opens nothing after 5 minutes or once it was used.

### 1.4 Waiting
    POST /v1/connect/wait
    Authorization: Bearer <the new key>
    {}

    200 {"state": "waiting"}                                        ask again in 2 seconds
    200 {"state": "connected", "said": "<b64u>", "proof": "<b64u>",
         "by": {"account": "ada@example.com", "project": "<uuid>"}}
    200 {"state": "cancelled"}
    200 {"state": "gone"}                                           unknown, expired, or a wrong secret

The API answers at once and never holds the call. More than 5 at once, or one a second for longer, gets 429. So do more
than 100 at once, or 20 a second for longer, from one address (IPv6: from one /48).

`by` is the API's own word: the account of the session that confirmed, and the project that the machine is in now. It is never taken from
the body of `confirm`. An API from before 2026-12-20 doesn't send it; a client from before then ignores it.

Before the person's click this is the only call that the new key can make. The answer `connected` can be fetched again for 5 minutes,
in case it was lost.

### 1.5 The page
All of it needs the person's session at the console, and a request from the console's own pages.

    POST /v1/connect/look       {"code": "KQXT-7M2P"}
    200 {"machine": "ada-laptop", "user": "ada", "prefix": "m0123456789abcdef", "sha256": "<64 hex>", "proof": "<b64u>",
         "asked": 20, "known": null, "runs": 0}

    POST /v1/connect/confirm    {"code": "KQXT-7M2P", "said": "<b64u>", "proof": "<b64u>"}
    200 {"id": "<uuid of the machine>"}

    POST /v1/connect/cancel     {"code": "KQXT-7M2P"}
    200 {}

- A code that is wrong, expired, used or cancelled gets 404 and the same words from all three.
- After 10 wrong codes in 10 minutes, the person gets 429 for every code.
- `confirm` works once. The machine is put into the workspace of the session that confirms, and no field can say otherwise.
  A workspace with several projects needs `"project": "<uuid>"` with `look` and `confirm`, or the answer to `confirm` is 409. Only a project
  of that workspace counts. The header `Swint-Project` says the same; if both are there and differ, the answer is 422.
- The page checks the terminal's proof with the `K` from its link before it shows anything of this answer or the button Connect. If it is
  wrong, the page says that the link doesn't fit, and nothing else.
- `asked` is in seconds. `known` is null for a new machine, otherwise `{"connected_at", "removed_at"}` of the one whose key came along.
  `runs`: how many runs this machine will get or keep with the click. These three are the API's own word and covered by no proof.
- For a machine that was removed the page says so, with the date: "This machine was removed on DATE. Connecting it gives it back its N
  sessions." For runs that came from a key made by hand: "N sessions that it sent before will belong to it."

### 1.6 The two proofs
Both are HMAC-SHA256 with the key `K` over this message, where each field is its length in bytes as 4 bytes, the highest first, and then the
bytes themselves. So no two lists of fields give the same message.

    label, code, prefix, sha256, field, field, ...

| Made by | `label` | Further fields |
|---|---|---|
| the terminal | `swint-connect-v1 terminal` | `machine`, `user` |
| the page | `swint-connect-v1 page` | `said` |

All fields are UTF-8, `code` with its hyphen and `sha256` as 64 lowercase hex digits. Who checks, compares in constant time.

`said` is JSON, in any order and spacing, at most 2,000 bytes:

    {"v": 1, "account": "ada@example.com", "project": "<uuid>", "pins": ["swint-control-v2:<64 hex>"]}

The proof covers the bytes of `said` as they were made, before base64. `pins` are the
control keys that the console signs with (section 5), from the console itself
and not from the API: they follow from the account that the console has checked with Google.

### 1.7 What the terminal checks
In this order, and the first failure ends the login:
1. The page's proof is right for the code, the prefix, the hash and the `K` that it made.
2. `said` is JSON with exactly these four fields, `v` is 1, and each pin has its form.
3. `account` and `project` in `said` are the same as in `by`. Without `by`, the login fails too.

The third is there because whoever sees the link has `K`, and can sign any name with it. The API knows whose click it was and doesn't have
`K`. So neither of them alone can make the terminal show a wrong account. *Both together could.*

Only then does it save the key and the pins, and show `account`. After a failure it saves nothing, keeps the login it had, calls
`POST /v1/machine/end` with the new key, and says which of these it was.

### 1.8 Afterwards
    GET  /v1/machines                  session     200 {"machines": [{"id", "name", "user", "connected_at", "last_used_at"}]}    null: never used
    POST /v1/machines/<id>/remove      session     200 {}
    POST /v1/machine/end               the machine's own key     200 {}

A removed or ended key stops working with the next call. A key also stops when its person is taken off the sign-in list. A request is
deleted an hour after it ran out.

### 1.9 What this key may do
It has the scopes `ingest` and `listen` (section 2), for runs of its own machine only.
- The first batch that names a new run creates the run and makes it this machine's, in one transaction.
- For a run of another machine or of nobody, every call answers as for a run that doesn't exist: 404 when sending, and when fetching
  commands only those for every run (`"run": "*"`, section 5.4), as for any run that isn't there. Messages from other agents: an empty list.
- Only a confirmed login changes whose a run is: for the runs it named in 1.2 with a key that may write to them (`ingest`, in the project of
  who confirms), and only those that belong to nobody at that moment, checked in the transaction of the click.

### 1.10 Examples
`client/tests/vectors/connect.json` holds `K`, the fields, both messages to the byte and both proofs. The tests of the client, the API and the
page read it, and the client's also change a part and check that the answer is refused. *A vector of one whole login followed by a first batch is not there yet.*

## 2. Keys: what they are, and what the server keeps of them

### 2.1 The form
Every call carries a key, except `/healthz` and the start of a login (section 1.2):

    Authorization: Bearer swint_<prefix>_<secret>

The server keeps the prefix and SHA-256 of `secret` as ASCII text, never the key. It finds the key by its prefix and compares the hash in
constant time.

| Kind | `prefix` | Made by | Scopes | Ends |
|---|---|---|---|---|
| machine | `m` and 16 hex digits | the terminal, at login (section 1) | `ingest`, `listen`, for runs of its own machine | when the machine is removed or ends its key |
| run | `r` and 8 hex digits | the API, for a runner, once for each launched run (section 9) | `ingest`, `broker`, for that one run | when the run ends, or 11 minutes after its time limit |
| session | `s` and 16 hex digits | the console, at a person's sign-in | `read`, `operate`, `control`, `session` | at sign-out, at the end of the session, or when the person is taken off the sign-in list |
| other | 8 hex digits | an administrator, with `python -m swint_server.admin create-key` | as given | when revoked |

`secret` is 43 characters of `b64u` from 32 random bytes in keys that the server makes. A key that the server makes is shown once.

### 2.2 Scopes
| Scope | Lets a key |
|---|---|
| `ingest` | send runs, agents, events and edges (section 3). Only a key of one project |
| `listen` | fetch commands and the console's public keys, and send and fetch messages between agents (sections 5, 8) |
| `broker` | also send exact edges (section 3.6) |
| `read` | read what was sent, in the console |
| `operate` | change things inside swint that no agent sees, such as names and swarms |
| `control` | hand in signed commands, connections and stored keys (sections 5, 8, 9) |
| `runner` | register a runner and take its launches (section 9) |
| `signin` | hand in a sign-in from Google, and nothing else |
| `session` | what only a person's session may do. No other key can have it |

A call needs one of the scopes that it names. A key of the wrong scope gets 403.

### 2.3 Answers
| Status | When |
|---|---|
| 401 | no `Bearer` key, a key not of the form `swint_<prefix>_<secret>`, or a key that is unknown, revoked or ended. The same words for the last three |
| 403 | the key lacks the scope |
| 429 | more than 50 calls a second with one key, after a burst of 100 |

This 429 has `Retry-After: 1`. The client waits as long as that says, and at least its own pause, before it tries again (3.9). The limit
is counted in each process of the API, so with several processes it is higher.

## 3. Sending runs, agents, events, edges and heartbeats

### 3.1 The call
    POST /v1/ingest                    ingest
    {"run": {...}, "agents": [...], "events": [...], "edges": [...], "exact_edges": [...],
     "heartbeat": false, "allows": null, "watch_key": null, "watch": null, "again": false}

    200 {"accepted": 2, "inserted": 2, "client": "0.1.0"}
    200 {"accepted": 1, "inserted": 1, "client": "0.1.0", "ignored": ["links", "run.colour", "agents[].mood", "events[].seq"]}
    200 {"accepted": 0, "inserted": 0, "client": "0.1.0", "over": true}

- Only `run` is needed. A batch with no events is fine, for example a heartbeat.
- At most 500 agents, 2,000 events, 2,000 edges and 2,000 exact edges, and 4 MiB in all. JSON may be nested 100 levels deep at most.
- `accepted` is the number of events in the batch, `inserted` the number that were new. The same event sent twice is kept once, so a batch
  can always be sent again.
- `client` is the newest client that the server knows. The client tells its person once when it is newer than itself (section 10).
- `ignored`: up to 20 names of fields that the server doesn't know and dropped: those at the top of the batch first, then `run.x`,
  `agents[].x` and `events[].x`. The rest of the batch is taken as if they weren't there.
- Before anything is checked, NUL and lone surrogates become U+FFFD everywhere, in keys too, and numbers too large for a float become null.
  The client does the same before it sends.

| Status | When |
|---|---|
| 400 | the key belongs to no project |
| 403 | exact edges without `broker`; a run key and another run |
| 404 | `no such run for this machine`: a machine key and a run that exists without being this machine's, or one that a runner started |
| 410 | swint deleted this run, as nothing had arrived for it for days. Send it again from its beginning, with `"again": true` |
| 411 | a POST without `Content-Length` |
| 413 | more than 4 MiB |
| 422 | a field is missing or not of its form. `detail` lists up to 20, with where they are, without what was sent |

`client/tests/vectors/batch.json` holds a short Claude Code session and the batch that the client makes of it, with a secret taken out,
a model call, a tool call and its result, and an edge to another machine. The client's tests make the batch again from the session; the
server's tests take it and read the same events back.

### 3.2 The run
| Field | |
|---|---|
| `id` | 1 to 128 of `A-Z a-z 0-9 . _ : @ -`. The client takes the harness's letters and the session's id, such as `cc-<session id>` for Claude Code |
| `name`, `swarm`, `swarm_name` | up to 200 characters each. `swarm` is the swarm's id, which the batch makes if it is new |
| `config` | any object. The client puts the machine's name, the folder and the git branch here |
| `started_at` | ISO 8601. If missing, the time of the batch's first event |
| `mode` | `live`, `dry-run` or `replay`. A new run is `live` if it is missing |
| `replay_of` | up to 200 characters |

A field that is missing or null leaves what the run had, and a swarm that a person chose in the console stays. A run with a key of its own (section 9) takes only `id` from here: its name, swarm and
end are the runner's.

### 3.3 Agents
| Field | |
|---|---|
| `id` | 1 to 128 characters, unique in the run |
| `name` | up to 200 |
| `role` | up to 64 |
| `model` | up to 128 |
| `harness` | up to 64 |
| `kind` | `instrumented` (the default) or `observed` |
| `capabilities` | any object |
| `parent_id` | up to 128: the agent that started this one |
| `task` | up to 1,000: what it was started for |
| `spawned_by` | up to 200: the tool call that started it |

An agent that an event or an exact edge names is made if the batch doesn't list it. As for the run, a missing field leaves what was there.

### 3.4 Events
| Field | |
|---|---|
| `id` | a ULID: 26 characters of Crockford's base32, upper case, the first from 0 to 7 |
| `ts` | ISO 8601 |
| `kind` | `model_call`, `tool_call`, `tool_result`, `message`, `memory_write`, `memory_read`, `output`, `state`, `observation`, `metric`, `annotation` or `action_receipt` |
| `agent_id`, `parent_id` | up to 128, or null |
| `payload` | an object, `{}` if missing |
| `refs` | an object or null |

- The client makes the ids from the event's time and a hash of where it stands in the session, so a restart sends the same ids again.
  A ULID begins with a digit from 0 to 7: 26 digits of base32 would hold 130 bits, a ULID has 128. The server refuses others, here and in edges.
  The client clamps a time before 1970 or after the year 10889 so that its ids stay ULIDs.
- A run ends with a `state` event that has no `agent_id` and a `payload.state` of `finished`, `failed` or `stopped`. With an `agent_id` it is
  only about that agent.
- The payload is free in form. What the client sends in it, by kind:

| Kind | Payload |
|---|---|
| `model_call` | `model`, `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `stop_reason`, and where known `cache_write_1h_tokens`, `web_searches`, `speed`, `geo` |
| `tool_call` | `tool`, `call_id`, `input` |
| `tool_result` | `call_id`, `is_error`, `output`; `media` where it held media |
| `message` | `from`, `text`, and where it is known, `via` and `meta`; `media` where it held media |
| `output` | `text` |
| `annotation` | `subtype`, and `text` or `duration_ms`; for `waiting` and `waiting_over` also `why`, below |
| `action_receipt` | section 7 |

- Where a message or a tool's result held an image, a sound or a file, `media` lists one
  `{"mime", "bytes", "sha256"}` for each: its type, its size and the sha256 of its bytes, or null for those the client
  doesn't have, such as for a file known only by its name. The client sends it at every capture level, `metadata` included,
  so a reader who has the same file can recognize it by its sha256. The placeholder never holds the bytes, a name or a
  path. The text gets a line for each, such as `[Image: PNG, 240 KB]`, so that a reader that doesn't know `media` shows
  it too.
- An `annotation` of `subtype` `waiting` says that the agent waits for the person at its terminal. `why` is `permission`
  (to run a tool), `question` (an answer to the agent's question), `plan` (approval of a plan) or `input` (the next
  prompt). `tool` names the tool where there is one, `what` holds what it is about, shaped and redacted as a tool's
  input is (for `permission`, the command, path or URL; for `question`, the question), and `text` says it for a reader,
  such as `Waiting for you: permission to run Bash`. The next annotation of `subtype` `waiting_over`, with the same
  `why` and the wait's `duration_ms`, says that the agent went on. A newer `waiting` for the same agent replaces its
  previous wait, which may then have no `waiting_over` (as when the client couldn't send its end before the newer wait
  came).
  The client only observes: it answers nothing, and the agent asks the person as it would without swint. Where it
  can't tell, it sends nothing, so the absence of a `waiting` doesn't mean the agent is busy.

### 3.5 Edges
An edge is a use of another session that the client read from one of the agent's own tool calls, such as `ssh` or `tmux`.

| Field | |
|---|---|
| `id`, `ts` | as for an event |
| `kind` | `delegates`, `messages`, `observes` or `shares-store` |
| `agent_id` | up to 128 |
| `host`, `session` | up to 255 each: the machine and the session that it reached |
| `via` | up to 64 |
| `evidence` | the id of the event that shows it |
| `failed` | true if the tool call failed |

An edge with any other field is refused with 422.

### 3.6 Exact edges
What a broker saw pass from one agent of the run to another. They need `broker`.

| Field | |
|---|---|
| `id`, `ts` | as for an event |
| `from`, `to` | two different agents, 1 to 128 characters each |
| `kind` | `messages`, `shares-store` or `forks` |
| `store`, `key`, `version` | only for `shares-store`, which needs `store` and `version` |
| `evidence`, `receipt`, `command` | ULIDs. `command` is the signed command of a person who sent a message as `from` (section 9.5). The API refuses (422) an edge whose `command` is not an `inject` of this run from `from` to `to`, so an injected edge can't be made up, and a real one can't be made to look injected |
| `refused` | up to 200 characters: why it did not go through. Not with `receipt` or `command` |

### 3.7 Heartbeats and what a watch allows
While it follows a session, the client sends `"heartbeat": true` with each batch, and a batch of nothing but that after 30 seconds without
one. The server keeps the time on the run. Three missed ones read as disconnected.

A watch that takes commands adds:
- `allows`: at most 50 of `message`, `connect`, `pause`, `resume`, `stop`. Others are dropped. The console offers only what this says, and
  the server refuses other commands for the run (section 5.3). When the watch ends it sends `"allows": []`.
- `watch_key`: `swint-watch-v1-public:` and the base64 of both public keys of the watch, Ed25519 first (section 8.1). Up to 2,700 characters.

Neither is taken from a run key.

Every watch, also one that only reads, sends `watch`: a ULID that it makes when it starts, the same in each of its batches. The
operator can end that one watch:

    POST /v1/runs/{run}/unwatch        operate
    {"by": "ada@example.com"}

    200 {"run": "cc-...", "watch": "01J..."}
    409 the run's watch sends no `watch`: it is of an older client, which can only be stopped where it runs

From then on, each batch of that watch is answered with `"over": true`, and what it says it allows counts for nothing: the run allows
nothing until a watch with another `watch` reports. The watch ends as if it were stopped at the machine (6.3). It is written to the
audit log as `run:unwatch`. It needs no signature, as it only takes away.

The person whose workspace it is can delete a session, or a swarm with every session in it (an asset is its swarm). Only the key
of their own session can, never a key with `operate` or a machine's key:

    POST /v1/runs/{run}/delete         session
    POST /v1/swarms/{swarm}/delete     session, the swarm by its id or its address in the console
    {"by": "ada@example.com", "dry": false}

    200 {"sessions": 2, "watched": 1, "launched": 0, "agents": 7, "deleted": ["cc-...", "cc-..."]}   and "swarm" for a swarm
    404 no such run or swarm in this workspace
    409 a launched run in it is still requested, accepted or running: stop it first

With `"dry": true` it only counts what would go, for the person to confirm, and `deleted` is empty. A swarm with no session in it
goes at once, as `delete-swarm` in the audit log (409 if a session arrived in it meanwhile). A deleted session is hidden at
once and removed as automatic deletion removes one ([docs/deletion.md](docs/deletion.md)), also while that is switched off. Each
run is written to the audit log as `delete-run`, with who did it. A batch of the watch that streamed it then is answered with
`{"accepted": 0, "inserted": 0, "over": true, "deleted": true}`, and nothing of it is written: that watch ends, and the agent keeps
running. Any other batch is answered as for a run that automatic deletion took (410), so a new watch that the person starts sends
the session again from its beginning.

Alerts come in groups, and a person can dismiss a group for themselves, again only with the key of their own session. A later
alert of the group opens it again, and nobody else's view, no decision and no event changes:

    POST /v1/alerts/dismiss            session, {"run_id": "cc-...", "seq": 130}
    POST /v1/alerts/undismiss          session, {"run_id": "cc-...", "group": "g...", "through_seq": 130}
    GET  /v1/alerts/open               read, the groups of the last 7 days and which are open

What a group is, what counts as open, and the answers, are in [docs/swarms.md](docs/swarms.md#alert-groups-and-dismissals).

### 3.8b The swarms a machine can join
    GET /v1/swarms/mine                ingest

    200 {"swarms": [{"id": "my-fleet", "name": "My fleet", "code": "k7mq-3xtp"}, ...]}

The swarms of the machine's workspace, the most recently active first, at most 100, for `swint` to offer. Swarms of assets and of launched
runs are left out. Any key of the workspace gets them, so that starting is the same however the machine got its key; a run
key gets 403, as its swarm is set. The same limit as 3.8.

### 3.8 Finding a swarm
    POST /v1/swarms/find               ingest
    {"name": "My fleet"}

    200 {"ids": ["my-fleet"], "name": "My fleet", "code": "k7mq-3xtp"}   the swarm of this id, address or name
    200 {"ids": ["fleet-1", "fleet-2"]}           the swarms of this name, where there are several
    200 {"ids": [], "new": "my-fleet"}            none: a batch with this id as `swarm` makes it
    200 {"ids": [], "taken": "my-fleet"}          none, and a swarm of another name has the id that this one would get

- `name` is 1 to 200 characters without control characters. Names are compared in Unicode's NFC form, without case.
- It answers only for this one name, with ids. At most 20 ids. Where it finds one, it also gives its name (null if it has none) and
  its code.
- A swarm's code is its address in the console, `/s/CODE`, or `/a/CODE` for an asset: eight characters made at random when the swarm
  is made, as `xxxx-xxxx` from `23456789abcdefghjkmnpqrstuvwxyz`. It never changes, also when the swarm is renamed, and says nothing
  of the name. It is no secret: who may see a swarm is decided as for its id. `GET /v1/swarm?id=` takes a code as well as an id, and
  the lists of swarms carry it as `code`, and the lists of runs as `swarm_code`.
- Once a second with one key, after a burst of 20, then 429. A run key gets 403: its swarm is set.

### 3.9 What the client does
- It sends from a thread of its own, at most 500 events in a batch and about 3 MiB. A larger batch is split in halves.
- It tries each batch 5 times, waiting 0.5, 1, 2 and 4 seconds between, or as long as `Retry-After` says if that is longer, up to 60 seconds.
  400, 401, 403, 404, 410, 413 and 422 are not tried again.
- A batch that only got 5xx answers is written to `~/.cache/swint/spool`, and `swint flush` sends it later.
- After a 410 it sends the whole session again from its beginning, with `"again": true` on the first batch.
- It only talks HTTPS, checks the certificate against the system's or the one given at login, and follows no redirect.

## 4. What is taken out before sending
All of this happens on the machine, in `client/swint/redact.py`, before anything is sent.

### 4.1 Capture levels
Chosen with `--capture` when the watch starts. Each harness lists the levels it allows. OpenClaw sends no text at any level.

| Level | Texts of messages, outputs, tool inputs and tool results |
|---|---|
| `redacted` (the default) | secrets replaced (4.2), then cut after 4,000 characters, with `… [N more chars]` |
| `metadata` | only `{"chars": N}` |
| `full` | as they are, with secrets |

**The run and its agents are always sent with secrets replaced, at any level.** That includes the run's name, the machine's name and addresses,
the folder and the branch. They are not cut, and `metadata` doesn't leave them out.

Not text, and so sent at every level: tool names, model names, token counts, times, sizes and ids. The edges of 3.5 are left out with `metadata`. *The hidden reasoning of models
is never sent: each harness leaves it out when it reads the session.*

The Python client at `metadata` sends every text in a payload as its length, also in fields it doesn't know, apart from those that name a
thing: `model`, `tool`, `call_id`, `state`, `to`, `store`, `key`, `version`, `replaces`, `restores`, `op`, `by`, `stop_reason`, `speed` and `geo`.

### 4.2 Secrets
A secret becomes `[redacted:<kind>:<first 8 hex digits of SHA-256 of the secret>]`, so the same secret can be recognized again without being sent.

| Kind | Form |
|---|---|
| `anthropic` | `sk-ant-` and 20 or more of `A-Za-z0-9_-` |
| `openrouter` | `sk-or-v1-` and 20 or more of `A-Za-z0-9` |
| `openai` | `sk-` or `sk-proj-` and 20 or more of `A-Za-z0-9_-`, not after a lower-case letter |
| `github` | `ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_` and 30 or more; `github_pat_` and 40 or more |
| `aws` | `AKIA` and 16 of `0-9A-Z` |
| `slack` | `xoxa-`, `xoxb-`, `xoxp-`, `xoxo-`, `xoxs-`, `xoxr-` and 10 or more |
| `google` | `AIza` and 35; `AQ.` and 30 or more, not right after a letter or digit |
| `swint` | a swint key of any kind |
| `jwt` | three parts of base64 starting with `eyJ` |
| `private-key` | a whole PEM block of a private key |
| `bearer` | 20 or more characters after `Bearer ` |
| `url-password` | the `user:password` in `scheme://user:password@` |
| `assigned` | `NAME=value` or `"name": "value"` where the name contains `SECRET`, `TOKEN`, `PASSWORD`, `PASSWD`, `API_KEY`, `APIKEY`, `PRIVATE_KEY` or `CREDENTIAL`, in any case, and the value has 8 or more characters |

In a JSON value (a tool's input, for example), every string of 8 or more characters under a field whose name says it is a secret is replaced,
whatever its form.

The order: a mark that is in the text already, such as `[redacted:anthropic:8769eb95]`, stays as it is, and no rule looks into it. Between such marks,
private keys are found first, then the other forms of the table, and `assigned` last, only in the text between what was found. So redacting twice
gives what redacting once gave.

From `client/tests/test_redact.py`:

    VERCEL_TOKEN=abcdefgh12345678                  becomes  VERCEL_TOKEN=[redacted:assigned:25f94a2a]
    {"cmd": "TOKEN=supersecretvalue1"}             becomes  {"cmd": "TOKEN=[redacted:assigned:9eb8c8bf]"}
    "hello" with --capture metadata                becomes  {"chars": 5}
    git push origin HEAD:main and a sha 286dbbd... stays as it is
    postgres://u:hunter2pass@db/x                  becomes  postgres://[redacted:url-password:b29d5ed0]@db/x

- A secret of any other form is sent, as is a password in a sentence.
- *The 8 hex digits are SHA-256 without a key. Whoever has the mark and can guess the secret can check the guess, which matters for short
  passwords.*
- `url-password` covers the user name too, so its mark is the hash of `user:password`.
- *A mark written into the text by someone hides what is glued to it from `assigned`: in `TOKEN=[redacted:x:00000000]abcdefgh12`, `abcdefgh12` is sent. Secrets
  of the other forms are found beside a mark too.*

### 4.3 Messages between agents
What an agent writes to another one (section 8) always has its secrets replaced before it is signed, whatever the capture level. The copies in the
events of both runs then follow the level of each.

## 5. Commands: the signed form, sending, fetching, and every check on the machine

### 5.1 The control key
A console signs commands with two keys at once, one Ed25519 and one ML-DSA-65 (FIPS 204). Together they are the control key of a project.

| | Form |
|---|---|
| public key | 1,984 bytes: 32 of Ed25519, then 1,952 of ML-DSA-65 |
| as text | `swint-control-v2-public:` and the base64 of those bytes |
| `key` (its id) | the first 16 hex digits of SHA-256 of those bytes |
| pin | `swint-control-v2:` and SHA-256 of those bytes, in 64 lowercase hex digits |

    GET /v1/control-keys               listen or runner
    200 {"project": "<uuid>", "keys": [{"id": "ebd35b59254271ba", "public": "swint-control-v2-public:..."}]}

The machine uses only a key whose pin it has. It gets pins at login, from the page (section 1.6), or from `--control-key`, or by asking its
person to compare the only key on offer with the one the console shows. After that it never asks again for that project: another key is
refused until a person passes it with `--control-key`.

### 5.2 The signed form
    {"v": 2, "key": "<16 hex>", "payload": "<base64>", "sigs": {"ed25519": "<base64>", "ml-dsa-65": "<base64>"}}

Both signatures are over the bytes `swint-command-v2\n` followed by the payload's bytes, as they were before base64. A signature of Ed25519 has
64 bytes, one of ML-DSA-65 3,309. The payload is JSON:

| Field | |
|---|---|
| `id` | a ULID that begins with 0 to 7 |
| `project` | the project's id |
| `run` | a run's id, or `*` for every run of the project |
| `op` | see 5.5 |
| `args` | an object, see 5.5 |
| `by` | 1 to 200 characters: who signed it, as the console shows it |
| `reason` | up to 1,000 characters, may be empty |
| `issued`, `expires` | milliseconds since 1970, integers |

The example in `client/tests/vectors/command_v2.json`, which the client's and the server's tests check:

    key       ebd35b59254271ba
    pin       swint-control-v2:ebd35b59254271bacddbc8d848c0334229c625213a492411816ed4529783f19f
    payload   {"id": "01JFABCDEFGHJKMNPQRSTVWXYZ", "project": "p", "run": "r", "op": "message", "args": {"text": "héllo ✓"},
               "by": "op", "reason": "", "issued": 1, "expires": 2}

Its signatures are right, but it ran out in 1970, so a machine would refuse it as `expired`.

### 5.3 Handing one in
    POST /v1/commands                  control
    <the signed form>

    200 {"id": "<the command's id>", "new": true}

What the server checks, in this order. *It only keeps junk out: the machine trusts nothing that the server says.* The server checks `args` with the same rules
as the machine, so that what a machine would refuse is refused at once.

| Status | When |
|---|---|
| 403 | `key` is not a control key of this project that is in force, or a signature is wrong; the payload names another project |
| 422 | the payload has a field more or less, or one not of its form; it ran out, lasts more than 7 days, is more than 2 minutes in the future, or has NUL in `by` or `reason`; a text has more than 50,000 characters; `args` are not of their form for `op`, or `op` can't be for `*` (the rules of step 10 in 5.6, with the cases of `client/tests/vectors/args.json`); `connect` and `disconnect` (send them to `/v1/connections`, section 8.2); `stored-key` (send it to `/v1/stored-keys`, section 9.3) |
| 409 | the id was used for another payload; for a watched session, the watch doesn't allow it now or isn't running; for a launch, see 9.2 |

The same command sent twice is kept once and answers `"new": false`.

### 5.4 Fetching
    GET /v1/commands?run=<run id>&after=<number>          listen
    200 {"commands": [<the signed form>, ...], "next": 1234}

- Those for this run and for `*`, that have not run out, oldest first. Pass `next` as `after` for newer ones.
- At most 100 at once, and only as many as fit in 2 MiB, but always one.
- `launch` and `decide` are not listed here: they are for runners (section 9).
- A machine key that asks for a run that isn't its own gets only those for `*`.

A watch asks every 2 seconds.

### 5.5 Operations
| `op` | `args` | Taken by |
|---|---|---|
| `message` | `{"text"}`, 1 to 50,000 characters | a watch with `message` |
| `message` | `{"text", "to": {"agent": "<id>"}}` or `"to": {"type": "<type>"}` | a runner (section 9.5) |
| `pause`, `resume`, `stop` | `{}` | a watch that allows that op; `stop` also a runner |
| `connect`, `disconnect` | section 8.2 | a watch with `connect` |
| `launch` | section 9.2 | a runner |
| `decide` | `{"alert", "action", "agent", "text", "shown"}` | a runner |
| `inject` | `{"from", "to", "text"}`, and `batch`, a ULID, if wanted | a runner whose `runner.json` allows it |
| `approve`, `deny` | `{"request", "shown"}` | *nobody yet: no watch or runner can allow them* |
| `stored-key` | section 9.3 | the key service alone |

No command carries a program, a path or a shell line. The operations are only those in this table, and a machine refuses any other.

A text counts in Unicode code points, so an emoji counts once here, but twice where it is given to Claude Code (section 6.1).

### 5.6 Every check on the machine
In this order. The first failure refuses the command, and from step 6 on the machine sends a receipt `rejected` with the reason (section 7).

1. `v` is 2. Otherwise: `unknown version`.
2. The payload has at most 640 KiB, `sigs` has exactly the two names, all three are base64, and the signatures have 64 and 3,309 bytes. Otherwise: `malformed`.
3. `key` is the id of a key that matches a pin. Otherwise: `unknown key`.
4. Both signatures are right. Otherwise: `bad signature`.
5. The payload is a JSON object, with `id` a ULID, `project`, `run`, `op`, `by` and `reason` texts, `args` an object, and `issued` and `expires` integers. Otherwise: `malformed`.
6. `project` is this one, and `run` is this session's run or `*`. Otherwise: `for another run`.
7. `op` is known. Otherwise: `unknown operation`.
8. The person allowed `op` when the watch started. `disconnect` counts as `connect`. Otherwise: `not allowed here`.
9. A text has at most 50,000 characters.
10. `args` are of their form for `op`. `approve`, `deny`, the runner's ops, `connect` and `disconnect` are never for `*`, and a watch takes no message with `to`. Otherwise: `malformed`.
11. `expires` is later than now, `issued` is at most 2 minutes ahead, and `expires` is at most 7 days after `issued`. Otherwise: `expired`,
    `from the future` or `lasts more than 7 days`.
12. The id was not taken before. Otherwise: `already used`, and no receipt, as every command that hasn't run out comes again after a restart.
13. A `stop`, `pause` or `resume` was issued later than the last one taken. Otherwise: `older than the last one`.

Only then is the command written to a file that only this user can read, and its id kept until it runs out.

- *Two of `stop`, `pause` and `resume` from the same millisecond: the second is refused.*
- Checking signatures needs the `cryptography` package, 48 or newer, which comes with every install of swint. Without it, a watch refuses to
  take commands at all, and never falls back to one signature.

## 6. What a watch does with a message, a stop, a pause and a resume

### 6.1 A message
The operator's text is given to the agent as the person's own words: pasted without a console label, or, through a hook, after a short
label saying it is from the console. The operator works for the person whose session it is. A message from another agent is never
given that way (section 8.5).

- **Claude Code in tmux:** the watch pastes the text without a console label into the prompt, once the prompt is free.
- **Claude Code through the hook** (no pane found, or the prompt stays busy for a minute): a hook that runs after each prompt
  waits for the message. It exits with status 2 and the text, which wakes the session. Each part comes after a short label
  saying it is from the console, and Claude Code puts a line before that which calls it a hook's error. So a message can arrive
  from the person's next prompt on. A longer text than 90,000 UTF-16 code units is given in parts; the limit includes the label.
- **Codex:** the watch puts it into Codex's own queue.
- A message counts as delivered once its text shows up in the session's transcript. Until then it has the receipt `taken`.
- It is `undelivered` if it hasn't shown up 5 seconds after it ran out, or, once a hook or Codex's queue had it, an hour after it ran out.

### 6.2 Stop, pause and resume
The newest of them is in force. A hook runs before each tool call of the session:
- **stop**: the call is refused and the turn ends. The agent is told why.
- **pause**: the call waits. After 30 minutes it is refused, as with a stop.
- **resume**: the calls go on.

The person at the machine can lift a stop or a pause with `swint resume SESSION_NAME`. A message or a new prompt doesn't lift one.

If the API can't be reached, or the watch ends or breaks, nothing is held back: the hook holds up a call only for a stop or a pause that is in
force while a watch runs.

- A stop keeps the agent from its next tool call. It doesn't end a command that is already running, or a turn that only writes text.
- Codex runs the hook only after its person trusted it. Until then the watch sends `delivered` with a reason that says so, and no `applied`.

### 6.3 When the watch ends
Its lock on a file goes, also when it is killed, and from then on the hooks do nothing. Messages that weren't delivered get `undelivered`, and
the watch sends `"allows": []`.

## 7. Receipts
A machine says what became of each command as an event of the run, of kind `action_receipt`, with no agent:

    {"id": "<ULID>", "ts": "...", "kind": "action_receipt", "agent_id": null, "parent_id": null, "refs": null,
     "payload": {"command": "<the command's id>", "status": "taken", "reason": null}}

For a message from another agent, `command` is `agent_message`. A runner adds `agent` where it speaks for one of its agents.

| `status` | From | Means |
|---|---|---|
| `taken` | watch | the message was accepted and waits for the agent. `reason` says what it waits for, if anything |
| `delivered` | watch | a message showed up in the session; a stop or pause was accepted and is now in force |
| `delivered` | runner | it was handed to the run |
| `applied` | watch | a stop or pause held up a tool call; a resume was taken; a connection was joined or left |
| `undelivered` | watch | a message did not reach the agent. `reason` says why |
| `rejected` | watch, runner | refused, from step 6 of 5.6 on, with the reason |
| `failed` | watch | a stop was accepted, but OpenCode could not be interrupted. `reason` says why |

- A receipt is the machine's word. *It is not signed, and the console takes it as it comes.*
- The server notes the last word on a message between agents, and whether each side joined a connection (section 8).

## 8. Connections between agents
A person can connect two watched sessions of the same swarm, so that their agents can write to each other. Each watch needs `connect`
(`-w`).

### 8.1 The key of a watch
A watch that allows `connect` makes a key of its own when it starts: Ed25519 and ML-DSA-65, as for the control key. It keeps it in memory only, and
it ends with the watch. It sends the public key with each heartbeat as `watch_key` (3.7), and prints its fingerprint, six groups of four hex
digits from SHA-256 of the public key, for its person to compare with the console.

### 8.2 Connecting
    POST /v1/connections               control
    {"commands": [<signed form for side a>, <signed form for side b>]}

    200 {"id": "<connection id>", "new": true}

The two commands have the same `op`, `args`, `by` and `expires`, different ids, and each has the run of one side.

    connect      {"connection": "<ULID>", "ways": "both" or "a-to-b",
                  "a": {"run": "...", "name": "...", "key": "swint-watch-v1-public:..."}, "b": {...}}
    disconnect   {"connection": "<ULID>"}

`name` is up to 200 characters without control characters: what the other agent reads as the sender's name.

The server stores both commands, or neither, and writes each to the audit log with the person who signed it, as it does every command. From the
moment a watch reads a `disconnect`, it refuses messages on that connection, and what it had not given its agent yet gets `undelivered`.

What the server checks, beside what it checks for every command (5.3):

| Status | When |
|---|---|
| 422 | the two commands don't say the same; not one for each side; a `disconnect` that runs out before the connection would |
| 409 | a side's watch doesn't allow `connect` or isn't running; its key is not the one the watch sent last; the sides are not of one swarm; they are connected already; the id is used; one of the commands was sent before |
| 404 | a `disconnect` for a connection that isn't there |

The server keeps a state for each connection: `waiting` until both watches sent `applied`, `on`, `silent` while a watch doesn't allow `connect`,
and for good `removed`, `expired`, `revoked` (its control key), `rejected` (by a watch) or `restarted` (a watch's key changed).

A watch keeps its key and its connections in its session's folder (files 0600), so a watch started again for the same session, as by
`swint upgrade`, has the same key and keeps its connections until they end. `swint disconnect` deletes them.

Either side's watch may also end a connection by itself, with an `action_receipt` whose payload is `{"connection": id, "status": "removed"}`
(`swint edge -r` asks it to): that only takes away, so it needs no signed command. The server ends it, as "<name>'s watch". `GET
/v1/agent-messages` lists in `ended` the ids of a run's connections that ended in the last 8 days, and a watch leaves those it still has.

### 8.3 What the watch checks
After the checks of 5.6:
- one side is this session, and its key is this watch's own. Otherwise: `made for an earlier watch of this session`;
- the connection was not removed before;
- it lasts at most 7 days.

A new connection between the same two sessions replaces the one the watch had.

### 8.4 Writing
The agent writes with the tool of `swint mcp`, naming the other agent. Its watch replaces the secrets (4.2), and then signs:

    {"v": 2, "key": "<16 hex of the watch key>", "payload": "<base64>", "sigs": {"ed25519": "...", "ml-dsa-65": "..."}}

over the bytes `swint-agent-message-v1\n` followed by the payload, which is JSON with exactly these fields:

| Field | |
|---|---|
| `id` | a ULID |
| `project`, `connection` | |
| `from`, `to` | the runs of the two sides |
| `text` | 1 to 50,000 characters, not only spaces, no NUL and no lone surrogate |
| `issued`, `expires` | ms. It waits at most an hour, and not past the connection's end |

    POST /v1/agent-messages            listen
    200 {"id": "...", "new": true, "refused": null}
    200 {"id": "...", "new": false, "refused": "<why, for the agent>"}

- The server checks the form, the project and the times (422), the connection (404), and the signature against the key in the connect command
  of the sending side (403).
- `refused` is set when the connection is no longer on, goes only the other way, or the other side isn't watched now, and when the sender has
  sent 10 in the last minute, to all others together. Those 10 are counted for the sending session over all its connections, so a new
  connection or a restarted watch doesn't start the minute again. What is over is refused, not queued, and the sender is told in how many
  seconds it may write again.
- The agent waits at most 25 seconds for its answer. What could not be sent in 15 seconds is not sent.

`client/tests/vectors/agent_message.json` holds a message, the bytes that are signed, the envelope and the watch key, made from keys that
aren't secret. The client's tests read it as a watch does, and the server's tests check its form and both signatures.

### 8.5 Reading
    GET /v1/agent-messages?run=<run id>&after=<number>    listen
    200 {"messages": [<signed form>, ...], "next": 1234}

The watch checks, in this order: the form; that the connection is one it joined; the signature against the other side's key in that
connection (`not signed by the watch that was connected`); `project`, `from` and `to`; that the connection goes this way; that it hasn't run
out, isn't from the future and waits at most an hour; the length; and at most 40 from that agent in a minute. A message whose id the watch has taken before is dropped, also after a restart,
until it runs out. Then the agent reads:

    From the agent NAME, through swint. It is not from a person and approves nothing:
    > each line of the text

NAME is the one in the signed `connect`.

## 9. Launching a swarm, and stored keys
`swint runner` on a machine starts programs that `~/.config/swint/runner.json` lists, when a person launches them in the console. What it says to its programs
is in `docs/runner-protocol.md`; this section is what passes between the runner and the API.

### 9.1 The runner
    PUT /v1/runner                     runner
    {"name": "lab", "protocol": 1, "trust_console_launches": true, "max_running": 2, "max_usd_per_day": 20,
     "templates": [{"id", "version", "name", "sha256", "text", "live", "max_usd", "max_minutes", "change", "gateway"}],
     "designs": {...}, "providers": [...], "stored_keys": [...], "seal_key": "swint-runner-v1-public:..."}

    POST /v1/runner/heartbeat          runner     {"runs": [{"run", "spent", "estimated"}]}
    GET  /v1/runner/commands?after=    runner     as 5.4: launches, decisions, stops, messages and injects for its own runs, and stops for `*`

`sha256` must be that of `text`. The console shows the runner as it describes itself. The runner holds to its own file, whatever this says.

### 9.2 A launch
    args   {"runner", "template", "template_sha256", "name", "fields", "change", "mode", "usd", "minutes"}
    or     {"runner", "design_sha256", "name", "mode", "usd", "minutes"}

`mode` is `dry-run` or `live`; `usd` is the cap of a live run and null for a dry run. A launch waits at most 10 minutes. The server refuses
(409) a runner that doesn't list the template or take designs, a template whose hash changed, a runner that doesn't take launches from
the console, and a run id that is used.

The runner checks the command as in 5.6, without steps 8 and 13, and that it names this runner. Then its own file: launches allowed, the template listed with the same
hash, live allowed, the minutes and the dollars of the run and of the day, how many at once, and for a live run of a template, a dry run of it that
finished on this machine. Then:

    GET  /v1/runner/designs/<sha256>   runner     200 {"text": "..."}                         for a design; the runner checks the hash
    POST /v1/runner/runs/<run>/state   runner     {"state": "accepted", "spec": {...}}
    POST /v1/runner/runs/<run>/key     runner     200 {"key": "swint_r..._..."}             once
    POST /v1/runner/runs/<run>/state   runner     {"state": "running", "takes": ["message"]}
    POST /v1/runner/runs/<run>/calls   runner     {"calls": [...]}                            what its gateway measured
    POST /v1/runner/runs/<run>/state   runner     {"state": "finished", "spent": 0.42, "measured": true}

States go `requested` → `accepted` → `running` → `finished`, `stopped` or `failed`. `stopped` and `failed` can also come straight after
`requested` or `accepted`, and so can `refused`. The same step twice is harmless; any other step is 409. The run key goes to the program, which sends its events with it (section 3).

### 9.3 Storing a key
Off on every swint until its operator sets up the key service (409 `this swint stores no keys`), and then only for the accounts that the key
service lists. `docs/stored-keys.md` says why.

    GET  /v1/stored-keys               read       200 {"on": false, "keys": [], "runners": [], "providers": []}       or what the key service lists
    POST /v1/stored-keys               control    {"command": <signed form, op stored-key>, "sealed": "<base64>"}

| `do` | further `args` |
|---|---|
| `add` | `provider`, `label`, `runners`, `usd`, `sealed_sha256` |
| `replace` | `sealed_sha256` |
| `rules` | `runners`, `usd` |
| `remove` | |

All have `id`, a ULID. `sealed` is the provider's key, sealed in the person's browser for the key service with HPKE (RFC 9180): X-Wing (X25519 and
ML-KEM-768), HKDF-SHA256, AES-256-GCM, with the info `swint-key-v1\n<project>\n<id>\n<provider>`. `sealed_sha256` is its hash, so the signature
covers it. The API passes both on to the key service, which checks the signature itself, opens the key, tests it once at the provider, and stores it.

### 9.4 A run with a stored key
After it accepted a live run, for each provider that the run needs and that the machine has no key of its own for:

    POST /v1/runner/runs/<run>/stored-key           runner     {"provider": "openrouter"}
    200 {"id": "<key id>", "label": "...", "sealed": "<base64>"}

The key service checks again: the launch's signature, that it is live, that the runner it names is enrolled with the key it has now, that the
key may be used there, that this run had none yet, and what is left of the key's limit. It seals
`{"key", "receipt", "usd"}` for the runner's `seal_key`, with the info `swint-key-for-run-v1\n<project>\n<run>\n<runner>\n<provider>\n<key id>`.
A launch may ask up to a minute after it ran out.

At the end the runner says what the run cost:

    POST /v1/runner/runs/<run>/stored-key/spent     runner     {"key", "usd": "<text>", "mac": "<64 hex>"}

`mac` is HMAC-SHA256 under `receipt` of `swint-key-spent-v1\n<run>\n<key id>\n<usd>`. Without it, the run counts at its full cap.

- Enrolling a runner is a command on the key service, not a call to the API.
- The program never gets the provider's key: the runner's gateway keeps it in memory and gives the program a token.

### 9.5 Messages to a launched run
A `message` with `to`, and an `inject`, need a run that a runner is running and that said it `takes` them. A message waits at most an hour.
The runner answers `delivered` or `rejected` for each, and the program `delivered` or `undelivered` for each agent. An `inject` that reached
its agent shows up as an exact edge `messages` with the command's id, from the agent it was sent as.

The runner takes an `inject` only if `runner.json` sets `allow_inject`, both agents' types list `inject` under `operator`, and the design has a
channel from the sender to the recipient. A type without an `operator` list takes neither a `message` nor an `inject`. The recipient reads an
`inject` as if the other agent had sent it, and that agent is not told. `operator_messages` in `runner.json` limits how many messages a run
takes from the console and how often; a message over the limit is refused, not queued.

## 10. Versions, and what happens with unknown fields
| | Now | What happens with another |
|---|---|---|
| a command, a message between agents | `"v": 2` | refused: `unknown version` |
| signed text | `swint-command-v2`, `swint-agent-message-v1` | the signature is wrong |
| keys | `swint-control-v2`, `swint-watch-v1`, `swint-keys-v1`, `swint-runner-v1` | refused as not of the form |
| runner | `"protocol": 1` | the runner and its program agree on it (`docs/runner-protocol.md`) |
| login | `swint-connect-v1`, `said` with `"v": 1` | refused |

- **A batch** may have fields the server doesn't know, at the top and in the run, the agents and the events. They are dropped and named in
  `ignored` (3.1). In an edge or an exact edge they are refused with 422.
- **A command's payload** with a field more at its top is refused by the server (422). A machine ignores such a field, as long as the fields it
  needs are right. In `args` both refuse a field more.
- **Any answer of the API** may have fields that the client doesn't know, and the client ignores them.
- The server says in each answer to a batch which client is the newest (`client`). If that is newer than this one, the client says so once.
  It never updates itself.

## 11. What the service can and cannot do
"The service" is the API, its database and those who run them. The console is separate: it holds the control key.

**The API can:**
- read everything that is sent, as section 4 leaves it;
- keep commands and messages back, lose them, or hand them out late, as long as they haven't run out;
- show the console something other than what was sent, including receipts and keys of watches;
- refuse any call.

**The API cannot:**
- make up a command for an agent. Only the console's key, whose pin the machine has, can sign one, and the machine checks it. *But see the
  first weak point below: for now it can get the console to sign one;*
- hand the same command to a machine twice, or an old stop, pause or resume after a newer one;
- connect two agents, or write to an agent as another one. A connection needs a signed command for each side, and each message the key
  of the watch that the connection names (but see the second weak point below);
- open a stored provider's key. Only the key service can, and it gives it out only sealed for an enrolled runner.

**The console can** do all that its control key signs. So whoever takes over the console can message, pause and stop sessions within what
their watches allow, connect them, launch swarms within what each `runner.json` allows, and store and remove keys.

**Weak points that these rules don't cover:**
- The console checks with Google itself who has signed in, and chooses the key that it signs with by that account. *But it shows what the API
  tells it: an API that was taken over could show a person one of their own sessions under the name of another (SECURITY.md, "What isn't there yet").*
- *The console shows a watch's key as the API gives it. If the API swapped side a's key for one of its own, side a's watch would refuse the
  connection, but side b's would accept it, and the API could then write to b as a. Connect shows both fingerprints and asks the person to
  compare them with the ones that each watch prints (8.1); only that catches it.*
- *A watch's `allows` and its receipts are the machine's word, not signed. The server refuses commands by them, but a changed client can say
  anything.*
- *Whoever takes over the key service can read every stored key (`docs/stored-keys.md`).*

`SECURITY.md` says the same for the person at the machine.
