# Harnesses that `swint` can watch

A harness is the program that an agent runs in, such as Claude Code. A watch streams a session that a person started in
one, and with their permission passes messages and control to it. Each harness is one module in `client/swint/`.

`harnesses.py` lists them, and its text says what each must provide. `tests/test_harnesses.py` checks that. Nothing outside a
module may ask which harness it is.

| Module | Reads | Takes |
|---|---|---|
| `claude_code.py` | the session's transcript and those of its subagents | `message`, `connect`, `pause`, `resume`, `stop` |
| `openclaw.py` | what our plugin for OpenClaw writes, never any text | nothing yet |
| `codex.py` | Codex's files for the session and its subagents, as versions 0.145.0 to 0.179.0 write them | the same, from 0.160.0 on: messages through Codex's own queue (`codex_queue.py`), pause and stop through a hook |
| `antigravity.py` | the conversation's transcript and those of its subagents, as `agy` 1.6.1 writes them | `message`, `pause`, `resume`, `stop`, through hooks |
| `opencode.py` | the session and its subagents from OpenCode's own server on this machine, as OpenCode 2.6.4 answers | `message`, `stop` |

## What a watch allows
A watched session was started by a person in their own terminal. Watching stays read-only unless that person asks for more, for
one session, when the watch starts. Stopping the watch ends it.

    swint [watch] [-t SESSION_TYPE] [permissions] SESSION_NAME [-s SWARM_NAME] [additional permissions] [options]

| Flag | What the console can do |
|---|---|
| `-r`, `--read` | Read the session, and nothing more. It is part of the other two |
| `-w`, `--write` | Send it messages, which it gets as if you had typed them, and connect it with other agents of its swarm, which can then write to it. None of it approves anything |
| `-x`, `--control` | Pause, resume and stop it |
| `--allow OP[,OP]` | Single operations by name: `message`, `connect`, `pause`, `resume`, `stop`. Anything else is refused, `approve`, `deny` and `inject` included |

Without any of these, the console can read and send messages on a machine that a person connected in the browser, and only read
with a key made by hand. `swint` at a terminal asks, with read and message as the default. `--allow pause` without `resume` leaves the session to its own person to resume, with
`swint resume SESSION_NAME`, and the watch says so at the start. The names of commands win over names of sessions, so a session called
`login` is given by its id. A first word that is neither gets one answer that lists both, and nothing of it is repeated:
after a mistyped `swint key`, it may hold a key.

**At the start,** with `-w`, `-x` or `--allow`:
1. This machine's key needs the scopes `ingest` and `listen`. If `listen` is missing, the watch says so and stops.
2. The first time, it shows the fingerprint of the console's control key and asks the person to compare it with the one in the
   console. The answer is kept on this machine. A different key later is refused, not asked about.
3. It says what is allowed, for which session and by which key, and that this ends when the watch ends.
   Nothing is held back if swint can't be reached or the watch breaks: a hook holds up a tool call only for a stop or a pause
   that is in force while a watch runs. A message or a new prompt doesn't lift a stop; `resume` or `swint resume SESSION_NAME` does.
4. It adds its hooks, for this session's id only, where the harness needs them, and takes them out when it stops. A hook left behind
   by a watch that was killed does nothing without a live watch, whose lock on a file it checks.

**`-s` takes a swarm's name or its id,** and the id wins. The watch asks the API before it starts (`POST /v1/swarms/find`). A
machine's key learns by that, for one text at a time, the ids of the swarms in its own workspace that are called so, or that the id
made from the text is taken. Not the list, no other name, no run, and nothing of another workspace. Somebody with a stolen key could
try names, at most one a second after the first 20.

**What the agent is told.** A message comes as information from outside, and its first line says who it is from: the swint
operator, or a connected agent. It is never the user's consent, and an agent may decline it. Where a harness can only show a
message as the person's own, as Codex does, our words stand before and after it and every line of it is quoted.

**In the console.** The watch reports what it allows with its heartbeat, and the session's page shows it. The API refuses a command
that the watch did not report in the last 90 seconds, and so does the machine. A watch that only reads reports nothing, so it does
not undo what a second watch of the same session allows. When the heartbeat ends, so does the permission. The message box is there
only with `message`, and says under it that the agent does not take it as approval from the person at its terminal.

**Waiting for you.** A Claude Code watch, also one that only reads, tells the console when the agent waits for the
person at its terminal (PROTOCOL.md, the `waiting` annotation), where files can be locked (below); other harnesses don't
yet (the table). It only observes: nothing answers for the person, and the agent asks them as it would without swint.

| Harness | How the watch knows |
|---|---|
| Claude Code | Two hooks for this session alone: `PermissionRequest` (a permission, `AskUserQuestion` as a question, `ExitPlanMode` as a plan) and `Notification` (`idle_prompt`, which Claude Code sends about a minute after a turn ends, as waiting for input; `elicitation_dialog`, an MCP server's question, as a question). `hook.py waits` writes a note into the session's folder (the tool, and only the field the wait is about, shaped by the watch's capture level) and exits at once, printing nothing; Claude Code shows its own prompt meanwhile, without waiting for it. A wait is over at the next later line of the same agent: of the main transcript for the main agent, with its agentId for a subagent. A note read after that line is sent as a wait that is already over |
| Codex | Nothing yet. Codex writes no approval into its files, and a `PermissionRequest` hook there would have to be trusted by the person and shows in Codex's screen |
| others | Nothing yet |

Nothing notes a wait in a dry run, or where files can't be locked the way Linux and macOS lock them (no `fcntl`). While
swint can't be reached the watch keeps its notes and what it knows of open waits, and sends them when it is back; a
note is removed only once it was sent or set aside to be sent. A watch that ends removes what it didn't read, and a
note that a hook was still writing then is removed by the hook.

## What is shared
| File | What it does |
|---|---|
| `stream.py` | Follows one or more growing files with one JSON object a line, in the order of their times. Sends batches, heartbeats and edges, and resumes where it stopped. The module gives it an object that turns a line into events |
| `hookfile.py` | Puts our hooks into a settings file laid out like Claude Code's, and takes them out. `named_hooks` does it for Antigravity's layout, where ours have a name. It keeps everything else in the file, a copy from before, and the file's permissions. For a harness without `args` in its hooks, all words go into `command` |
| `hook.py` | What such a hook runs: `act` before a tool call, for pause and stop, `hold` for the same in Codex, `agy` for all of it in Antigravity, `wait` after a prompt, for messages, and `waits`, which notes that the session waits for the person |
| `control.py` | Fetches signed commands, checks them, leaves them in the session's folder, and reports what became of each. It asks the module only `given(line)` and `typed(line)` |
| `mcp.py` | Lets a session read messages and write to connected agents, for any harness that speaks MCP |

## From a message to "delivered"
1. `control.py` accepts a signed message and leaves it in the session's folder. Receipt: **taken**.
2. The harness is given it. How is the module's affair: Claude Code has a hook that waits in the background. Where Claude
   Code runs in tmux, the watch writes the operator's messages into its prompt instead (`claude_code.paste`), only while the
   prompt is empty, and only into the pane that Claude Code noted for that very process; other agents' messages still go
   through the hook.
3. `sync` hands every line of the transcript to the listener. If `given(line)` has the whole text, the receipt is
   **delivered**. If that doesn't happen in time, it is **undelivered**, with the reason.

So a harness can only take messages if its transcript shows what came from outside, apart from what the agent or a tool wrote.
Otherwise an agent that quotes a message would count as having received it.

## Adding one
1. Write the module with `TAKES = ()` and add it to `HARNESSES`. `swint -t NAME SESSION_NAME` then reads, and refuses `-w` and `-x`.
2. Make ids of events from something in the file that stays the same, such as a line's own id, so that reading it twice sends
   nothing twice. Give `RUN` a prefix of its own.
3. Never send a model's hidden reasoning. Pass every text through `redact.shape`. Names and titles are untrusted text.
4. Check the version of the file's format where it has one. For one that the module doesn't know, say so and stop. Wrong
   numbers are worse than none. Where versions follow each other quickly, as with Codex, a newer one may be read with a notice, as
   long as every line still looks as expected.
5. Then add operations to `TAKES`, one by one, each after a trial in a session that a person started. A message must arrive
   with its label, must not look like the person, and must approve nothing.

A harness whose sessions are no files, such as OpenCode, gives each one a path that ends in its id and provides `active(path)`
for when it last changed. `opencode.py` reads from OpenCode's server with the password that the server keeps in its own file,
and may only make the calls in its `CALLS`; `tests/test_opencode.py` fails if that list grows. Reading needs three of them; a message
(with `-w`) and a stop (with `-x`) one more each.

OpenCode takes the operator's message itself, as a prompt: OpenCode records it as what the person wrote, since the operator
speaks for them. It keeps our id in the message's metadata, which the model doesn't see, and swint chooses OpenCode's id for the
message as well, so "delivered" is exact either way. Agents' messages never come this way, as `-w` gives OpenCode no `connect`.
Older swint gave messages as OpenCode's "synthetic" kind; those still show as the operator's. Tried with a stand-in model in
OpenCode 2.6.4, when messages were still synthetic (the prompt call is not yet tried in OpenCode itself):

| The session | What happens to the message |
|---|---|
| is idle | it begins a turn with it at once |
| is at work | it arrives before the next call to the model |
| asks the person for a permission | it waits; the question stays open, and is not answered by it |
| was interrupted by the person | it begins a turn, as when idle |

OpenCode could take back a message that it has not delivered yet, but that would be a call outside the fixed list, so `withdraw`
gives nothing back. A message that waits past its time is reported as undelivered, and may still arrive later.

A stop interrupts the session and each of its subagents, which work on their own: interrupting the parent leaves a busy
subagent running. `halt(session)` does that; `control.py` calls it for a harness that has it, and keeps no stop in force afterwards,
so the person can give the session a new prompt at once. OpenCode cannot be paused without a plugin, and swint has none, so `-x`
gives only `stop` and says so.

The session's folder is named after its id alone, so ids must not repeat between harnesses. UUIDs don't.

**Antigravity CLI** (`agy` 1.6.1) was tried in conversations in its terminal, together with `swint -t antigravity -wx` and our own hooks, with stand-ins
for the model and for swint:

| What | How |
|---|---|
| a message | `PreInvocation`, before each call of the model, gives it as a `systemMessage`. It never uses `userMessage`, which would stand there as the person's words. Nothing wakes an idle conversation, so it waits until they write again |
| "delivered" | the transcript has a line from the source `SYSTEM_SDK`, which only agy writes, with the whole text |
| pause | `PreToolUse` holds the call, then denies it after 30 minutes. agy waits 40: after its limit it would go on as if there was no hook |
| stop | `PreToolUse` denies the call, and `PostInvocation` ends the turn. To end it already in `PreInvocation` left the screen hanging |
| subagents | pause and stop hold them too. Messages go to the conversation alone |
| an open question | a message doesn't answer it, also if it comes right after the person's yes: that yes counts once, and agy asks again before the next command. A stop or pause that comes while the question stands begins **with the next call**: a yes still runs the command that was asked about |
| after a stop | a new prompt begins a turn, but its first tool call is denied and ends it, until somebody resumes |
| a hook that fails | without Python, `hook.py` or its folder, with an error or a wrong answer, agy goes on and still asks before commands. So there is then no pause or stop |
| several watches | the hooks stay until the last watch ends. Hooks of others go on, and stay in the file with the same content, though its spacing can change |

The hooks never answer agy's question whether a command may run: they print nothing that allows a call. Not tried yet:
connecting two agents.

**A harness that takes messages itself** needs no hooks for them. Its module has `push`, `withdraw` and `rests` (see `harnesses.py`), and the watch
hands each message over as a whole. What was tried with Codex, in a session that a person had open:

| The session | What happens to the message |
|---|---|
| is idle | it begins a turn with it, within 10 seconds |
| is at work, or asks the person something | it waits for the end of the turn. An open question isn't answered by it, whatever it says |
| was interrupted by the person (Esc) | it waits until they have written there again, and the console says so |
| is closed | it waits until the message's time is over, then the watch takes it back |

Codex writes the id we gave a message into its transcript, so "delivered" is exact. It shows the message as the person's own, so
`commands.framed` puts our words before and after it and quotes every line in between.

**Our short visit to Codex** (`codex app-server` over its standard input) must not disturb the Codex that the person runs. Read in the source of
0.179.0 and tried on Linux with 0.160.0, 0.174.0 and 0.179.0:
- It takes neither the lock nor the socket of the background server. Both share only the database, which is made for several programs at once, also of
  different versions: 30 visits while a session worked, half of them by another version, changed nothing for it.
- With the person's login it would renew that login when it is about to expire. Each saved token can do that once, so a visit that is cut short, or
  meets their own Codex doing the same, could sign them out. So it runs with `cli_auth_credentials_store="ephemeral"`, which shows it no login. It then also
  asks nothing of the network. Plugins and remote control are off for it.
- The source has nothing of its own for macOS here, apart from how a linked Codex folder is treated. Not tried there.

**A hook that the person has to trust.** Codex remembers trust by the hook's exact text and its place in the file. So there is one hook for all
sessions, `hook.py hold FOLDER`, and it learns from its input which session asks. A session reads its hooks when it is opened, so one that was open before the watch
has to be opened again. If the agent runs something and the hook was not asked, the watch and the console say so. The hook may only answer with a
denial: Codex takes an answer with `continue` in it for a mistake, and lets the call go on. It is asked for subagents too, with the id of the
main session, but not when the agent types into a command that is already running, nor for a web search.