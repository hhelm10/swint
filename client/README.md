# swint

Manage and monitor your swarms in real time. `swint` streams what an agent does (messages, tool calls, results and
token use) to a swint server. It needs Python 3.9 or newer, and installs one package, `cryptography`, to check signed commands.

**What it sends, what the console can do, and what it can't protect against:
[SECURITY.md](https://github.com/hhelm10/swint/blob/main/SECURITY.md).** Read it before you start a watch.

In short:

- A watch sends the whole session from its beginning, with its subagents.
- `-r` limits what the console can do, not what is sent. `--capture metadata` sends lengths in place of text.
- Stopping a watch deletes nothing.
- What the SDK couldn't send waits in `~/.cache/swint/spool`. `swint flush` sends it only to the server and key it was meant
  for, unless you add `--anywhere`.

Install it with uv or pipx. Both put the `swint` command in their folder for commands (`~/.local/bin` on Linux and macOS):

    uv tool install swint
    pipx install swint       # or this

From a checkout of this repository, in its top folder:

    uv tool install ./client

If your shell then can't find `swint`, that folder is not on your PATH. Run this once, and open a new terminal:

    uv tool update-shell            # or, if you used pipx: pipx ensurepath

For a PyPI install, run `uv tool upgrade swint` or `pipx upgrade swint` to update. For a git install or a local checkout,
`swint upgrade` uses the source it was installed from.

To remove it, run `swint disconnect`, which stops all watches and ends this machine's key, then
`uv tool uninstall swint` or `pipx uninstall swint`. This leaves this machine's key and settings in `~/.config/swint`, and swint's
notes in `~/.local/state/swint` and `~/.cache/swint`: delete these folders.

Then run:

    swint

The first time, it shows a link. Open it, sign in, check that the page shows the same code, and choose Connect. Then choose a swarm, or
name a new one, and the agents to add. Agents that work together are a swarm. Press `p` there to change what the console can do:

    read
    read and send messages (default)
    read, send messages, pause and stop

swint connects agents in the background, also when you close the terminal:

    swint ls                        # list agents managed by swint here
    swint ls NAME                   # one in full, with its log
    swint stop [NAME]               # stop watching; the agent keeps running
    swint disconnect                # stop all watches and end this machine's key
    swint upgrade                   # update swint the same way as it was installed, and restart the watches
                                    # (installed from git: to the newest commit, also at the same version)

`swint stop` asks before it stops; `-f` skips the question, and `--all` stops every watch.

A watch ends when you stop it, when the machine restarts, or when the console ends it. After a restart, `swint` offers to start
the watches again. While it runs, the watch sends a heartbeat every 30 seconds, so swint can tell an idle agent from a watcher that is gone.

To add one session to a swarm in one line:

    swint -t SESSION_TYPE -w SESSION_NAME -s SWARM_NAME
    swint -t claude -wx "my session" -s "My fleet"        # for example

SESSION_TYPE is claude, codex, antigravity, opencode or openclaw. `-s` takes the swarm's name or id, in any case. If no swarm
has that name, the watch makes one and says it is new, so check that line for a typo. If several share the name, it lists their
ids and stops. `--foreground` keeps the watch in the terminal until Ctrl-C. All options: `swint --help-watch`.

To connect two agents managed by swint, add an edge between them:

    swint edge Orchestrator Reviewer        # both ways
    swint edge -o Orchestrator Reviewer     # only from Orchestrator to Reviewer
    swint edge -r Orchestrator Reviewer     # remove it

Both need `-w`. Only the console can sign an edge, so swint shows a link to the swarm with the edge filled in, and you confirm it
there, as with "Connect to another agent" on the swarm's map. Removing an edge needs no console where one of the two is watched on
this machine. The swarm is that of whichever of the two is watched here; where neither is, give it with `-s SWARM_NAME`. When an edge
is added or removed, swint tells each agent. An agent writes along it from its own shell, with
`swint send NAME "text"` (or the text on stdin); its watch signs and sends it. Codex's sandbox keeps that command from writing, so swint adds its MCP server to Codex
when a watch that allows connections starts, and in `swint edge`: a Codex agent writes with the tool `send_message`.

The watcher then also reports which other sessions the agent reached through `ssh` and `tmux` (see [swarms.md](https://github.com/hhelm10/swint/blob/main/docs/swarms.md)).

A Codex session can be watched too. With `-w` the console, and agents you connect it with, can write to it through
Codex's own queue, and with `-x` the console can pause and stop it. Both need Codex 0.160.0 or newer. `-x` adds a hook that Codex asks you to trust:
open the session again after you started the watch, and choose "Review hooks"; swint tells you so.
To hand a message over, swint starts `codex app-server` for a moment, without your login and beside any Codex that is running. `-w` and `-x` were
tried on Linux, in the terminal with and without Codex's background server. macOS and the Codex desktop app are untested.
Reading works with sessions that Codex 0.145.0 or newer started, and was
tested up to 0.179.0 on Linux; macOS and Windows are untested. Codex may change the format of its session files: swint then says so
and stops rather than show something wrong. If you start Codex with another CODEX_HOME, set the same one for swint.

    swint -t codex                  # list Codex sessions on this machine
    swint -t codex "my session"     # by name, id or how the first prompt begins

A conversation in Google's Antigravity CLI can be watched too:

    swint -t antigravity my-conversation

With `-w` the console can write to it, and with `-x` it can pause and stop it. Both add hooks to `~/.gemini/config/hooks.json`, which go when the
watch ends. Nothing can wake an idle conversation there, so a message arrives once the person writes again. Connecting it with other agents
is not possible yet. If a question of Antigravity's is open when a pause or stop arrives, a yes still runs that one command. This was tried
with version 1.6.1 on Linux.

A session of OpenCode 2 can be watched too. swint reads it from OpenCode's own server on this machine, with the password that
OpenCode keeps in `~/.local/state/opencode/service.json`. The password stays in memory, and goes only to that server on
127.0.0.1. On Linux each call first checks that what listens on that port is yours, so that the password can't go to another
user of the machine if OpenCode's server has stopped; on macOS that can't be checked, and the watch goes on without. The watch makes only a fixed set of calls there: it reads, and with `-w` adds messages, with `-x` interrupts. An
OpenCode session can be stopped from the console, but not paused; a stop interrupts each of its subagents too. Tested with
OpenCode 2.6.4 on Linux. A session started with `--standalone` has no such server and cannot be watched.

    swint -t opencode               # list OpenCode sessions on this machine
    swint -t opencode "my session"  # by title or id
    swint -t opencode -wx "my session"

An OpenClaw assistant can be watched as well, through [a plugin](https://github.com/hhelm10/swint/blob/main/plugins/openclaw/README.md). swint then sees when it is in touch with whom, under pseudonyms, and which tools it uses, never text:

    swint -t openclaw main

If you run your own swint server, use its https address instead.

From your own code:

    import swint
    with swint.init(name="lit review") as run:
        agent = run.agent("researcher-1", role="researcher")
        agent.output("found three papers")

- It only talks HTTPS, and refuses untrusted certificates and redirects.
- By default, text that looks like a secret is redacted before it leaves the machine. Redaction matches patterns, so it
  can miss unusual ones. With `--capture full`, text is sent unmasked. `--capture metadata` leaves out message, command and output text, but still sends
  session names, folder paths, tool and model names, and sizes.
- For recognized attachments, swint sends the media type and, when available, byte count and SHA-256 fingerprint.
  Identical files can be recognized across uploads. This holds at every capture level, `metadata` included. The
  placeholder excludes the file's bytes, name and path.
- Your model keys are never needed.
- If the server is down, your agent keeps working.

Early release: expect changes. Developed by The MARC. MIT licensed.

## Starting swarms from the console
`swint runner` lets an operator start a swarm from the console that runs on your machine, with your code and your model keys. It starts only the programs you list in `~/.config/swint/runner.json`, within the limits you set there,
and takes launches only after you turn them on. See [runner.md](https://github.com/hhelm10/swint/blob/main/docs/runner.md).

    swint key add openrouter        # or openai, anthropic, google: the key stays on this machine, for live runs
    swint runner --check            # what could be launched, and what is missing
    swint runner --try TEMPLATE     # one dry run, without a server
    swint login --runner --url https://your-server
    swint runner

## Letting an operator step in
You decide for each session what the console can do, when you start its watch. Linux and macOS.

    swint -r SESSION_NAME                  # the console can read
    swint -w SESSION_NAME                  # it can also send messages and connect the agent with other agents
    swint -wx SESSION_NAME                 # it can also pause, resume and stop
    swint SESSION_NAME --allow pause       # exactly one more operation

Without `-r`, `-w`, `-x` or `--allow`, it is as `-w` where you connected this machine in the browser, and as `-r` with a key made by
hand. Nothing that arrives approves anything.

Connecting the machine in the browser also confirms the console's control key. With a key made by hand, the first watch shows its fingerprint and asks you to compare it with the one your operator gives you. Where nobody can answer, pass it with `--control-key swint-control-v2:...`.
The watch adds what it needs to your Claude Code settings, for this session only, and takes it out when it ends. The running session needs no restart. What you allowed ends with the watch, also if it is killed.

Where Claude Code runs in tmux (Linux), the watch writes your messages from the console into its prompt, and the agent takes them as your own words. A message waits while something is written in the prompt or Claude Code asks something there; after a minute it comes through the hook instead. A busy session takes it once the step it is at is over. Outside tmux, messages come through a hook from your next prompt in the session on: Claude Code shows them as the output of a hook, and the agent is told they are not your input, though they say that you sent them from the console. Messages from other agents always come through the hook, marked as theirs.

| | Scopes of the machine's key |
|---|---|
| read only, `-r` | `ingest` |
| read and message, `-w`, `-x`, `--allow` | `ingest` and `listen`, which a machine connected in the browser has. Without `listen`, the watch says so and takes no commands |

Commands are signed, and only ones made with the key you confirmed count. They can stop, hold
or message the agent, never run anything themselves. An agent can still act on a message, within its own permissions.

`swint resume SESSION` lifts a stop on your side. `swint uninstall claude-code` removes what a killed watch left in your settings, also the hooks of the former `swint install`, and forgets the console's key. Your other settings stay as they were.
