# The modules of `swint`

All of them are in one folder for now. Here they are by group, with what each one is. The names that are easy to confuse
are spelled out at the end.

## The package
| Module | What it is |
|---|---|
| `__init__.py` | `swint.init`, `Run`, `Agent`: the Python API |
| `client.py` | runs, agents and events, sent in the background in batches; sending never blocks or breaks the agent |
| `redact.py` | replaces secrets before anything leaves the machine |
| `media.py` | the placeholder sent in place of an image or a file: its type and, when known, size and sha256 (a known file can be recognized by it); it never holds the bytes, name or path |

## The command, and watching a session
| Module | What it is |
|---|---|
| `cli.py` | `swint` and its commands: the entry point |
| `watch.py` | `swint` and `swint watch`: finds the session and its swarm, says what is allowed, and starts the watch |
| `watches.py` | the watches that run in the background: `swint ls`, `swint stop` |
| `background.py` | a watch in the background, as `python -m swint.background RUN` |
| `connect.py` | what a person sees when connecting this machine: the link, and `swint login` |
| `login.py` | connecting this machine with one click, as PROTOCOL.md, section 1, describes it |
| `edge.py` | `swint edge`: connects two watched agents of one swarm |
| `send.py` | `swint send`: an agent writes to an agent it is connected with, from its own shell |
| `upgrade.py` | `swint upgrade` |
| `keys.py` | `swint key`: the model keys of this machine, for the runner's gateway |
| `offsets.py` | how far each session of this machine was sent |
| `menu.py`, `terminal.py` | choosing from a list, and single keys and the clipboard, at a terminal |

## Harnesses: the programs agents run in
| Module | What it is |
|---|---|
| `harnesses.py` | the list of harnesses, and what each module must provide (docs/harnesses.md) |
| `claude_code.py` | Claude Code |
| `codex.py` | Codex |
| `codex_queue.py` | messages for an open Codex session, through Codex's own queue |
| `antigravity.py` | Antigravity CLI (`agy`) |
| `opencode.py` | OpenCode, from its own server on this machine |
| `openclaw.py` | OpenClaw, from what plugins/openclaw writes |
| `stream.py` | follows a session that is written as growing files, one JSON object a line |
| `edges.py` | who an agent reached: other sessions named in the shell commands it ran |
| `hookfile.py` | puts our hooks into a harness's settings file and takes them out |
| `hook.py` | the hook a harness runs, by its path: it holds, stops and wakes the session. Never moved |

## Intervention: commands from an operator, and messages between agents
| Module | What it is |
|---|---|
| `commands.py` | checks a signed command before anything acts on it (PROTOCOL.md, section 5) |
| `control.py` | takes the commands for one watched session and leaves them for the hooks |
| `links.py` | writes to another agent that a person connected (PROTOCOL.md, section 8) |
| `mcp.py` | `swint mcp`: the MCP server beside a session, through which it reads the operator's messages and writes to connected agents |
| `tools.py` | adds `swint mcp` to Codex's configuration |

## The runner, and the formats of model APIs
| Module | What it is |
|---|---|
| `runner.py` | `swint runner`: starts the swarms an operator launches (docs/runner.md) |
| `runner_child.py` | one running swarm: the program a launch started, and its limits |
| `runner_config.py` | what runner.json says and allows |
| `template.py` | swarm templates: checks one and fills it in |
| `swarm.py` | carries out a swarm spec, as `python -m swint.swarm` |
| `swarm.schema.json` | the format of a swarm spec; `spec/swarm.schema.json` is the same file, and tests check it |
| `schema.py` | checks a value against that schema, without dependencies |
| `gateway.py` | the model gateway of a run, on localhost (docs/gateway.md) |
| `messages.py` | a conversation in the format of Anthropic's Messages API |
| `responses.py` | the same in OpenAI's Responses API |
| `contents.py` | the same in Google's generateContent |

## The sandbox: parked, not in use
| Module | What it is |
|---|---|
| `sandbox.py` | starts an agent's program in gVisor |
| `folders.py` | which folders of this machine an agent with a shell may see |
| `changes.py` | what an agent changed in its copy of a repository, as a new branch |

## Cryptography
| Module | What it is |
|---|---|
| `sealed.py` | sealing for one reader: HPKE with X-Wing (docs/crypto.md) |
| `signing.py` | how a console signs what it sends to agents; `commands.py` checks it |

## Names that are easy to confuse
| These | Are not the same |
|---|---|
| `edge.py`, `edges.py` | the command that connects two agents; who an agent reached, read from its shell commands |
| `mcp.py`, `tools.py` | the MCP server itself; adding it to Codex's configuration |
| `messages.py`, `links.py`, `send.py` | Anthropic's API format; messages between connected agents; the command an agent writes with |
| `commands.py`, `control.py` | checking a signed command; taking them for one session |
| `watch.py`, `watches.py` | starting one watch; the watches that run in the background |
| `hook.py`, `hookfile.py` | what the harness runs; putting it into the harness's settings |
| `connect.py`, `login.py` | what the person sees when connecting; the protocol underneath |

In the server (`server/swint_server/`):

| These | Are not the same |
|---|---|
| `net.py`, `network.py` | where a call comes from, and how many one address may make; who reached whom in a swarm |
| `connect.py`, `connections.py` | connecting a machine (`swint login`); connections between two watched sessions, and their messages |
| `commands.py`, `messages.py` | signed commands of an operator; the operator's messages to the agents of a run |
