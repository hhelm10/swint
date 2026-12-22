# What swint sees and can do

swint lets you manage and monitor the agents on your machine from a console, which can step in only if you allow it. This page says what that means for your data and your
machine. It describes version 0.1.0, as of 2026-12-19.

## What leaves your machine
Connecting a machine sends its name, your user name on it, swint's version and the pairing code. Connecting again with an earlier key
also sends the ids of up to 1,000 of its sessions (those it sent before, or else all of them), so that swint can move what it has to the
new key; nothing of their content. After that, nothing is sent until you choose an agent in `swint`, or name one with
`swint SESSION_NAME`, and then only that session and its subagents.

**The whole session is sent, from its beginning,** not only what happens from then on. `-r` limits what the console can do, not what
is sent. Stopping a watch doesn't delete what was sent. A watch started again on a deleted session sends it again from its beginning.

The Python SDK keeps a batch it couldn't send in `~/.cache/swint/spool` (or `$SWINT_SPOOL`), readable only by you, until `swint flush`
sends it, only to the server and key it was meant for, unless you add `--anywhere`. Delete the folder to drop what
waits there.

| | By default | With `--capture metadata` |
|---|---|---|
| **Claude Code, Codex, Antigravity CLI, OpenCode** | What you and the agent write, tool calls and their results, the first 4,000 characters of each | Only the length of each |
| | Session, agent, tool and model names, folder, branch, the machine's name, the machine's network addresses and the name of the `tmux` session (not for every kind of agent), times, sizes, token counts | The same |
| **OpenClaw** | Never text, names or numbers. When and on which channel your assistant is in touch with a contact, who gets a made-up name, and which tools and models it uses | The same |

- With Claude Code and Codex, swint also sends which other machines and terminal sessions your agent reached by `ssh` or `tmux`. It reads
  that from the commands, and leaves it out with `--capture metadata`.
- Masking secrets is the default. `--capture full` sends captured message, command and output text unmasked, secrets included,
  and uncut, except what a wait is about, cut to 200 characters.
- The hidden reasoning of models is never sent.
- **Images and files: a placeholder, never the file.** For recognized attachments, swint sends the media type and, when available, byte count and SHA-256 fingerprint. Identical files can be recognized across uploads. This holds at every `--capture`
  level, `metadata` included: someone who has a file can tell from the fingerprint that it is the one. The placeholder never
  holds the file's bytes, its name or where it lies on your machine.
- **Secrets are found by their form,** such as common provider keys, `password=...` and private keys, and replaced before anything is
  sent. A password in a plain sentence is not found. Don't rely on it for something that must not get out.

## What the console can do
| You choose | The console can |
|---|---|
| read, or `-r` | read |
| read and message, or `-w` | also send messages, which the agent gets as if you had typed them, and connect the session with other agents, which can then write to it, marked as from them |
| read, message, pause and stop, or `-wx` | also pause, resume and stop it |

- **A message from the console reaches the agent as yours,** and it acts on it. In tmux the text is pasted without a console label; through the
  hook (no pane found, or the prompt stays busy for a minute) each part comes with a short label saying it is from the console. Whoever can use your
  console as its operator can tell your agents what to do, as you could. They still can't approve what the agent asks you.
- **Where you say nothing, it is read and message** if a person connected this machine in the browser, and read only with a key made
  by hand. `swint` shows which before anything starts, and `swint ls` shows it afterwards.
- **A watch runs in the background, also when you close the terminal.** What it allows lasts until the watch ends: with `swint stop`
  or `swint disconnect`, when the machine restarts, or when somebody chooses Stop watching in the console. After a restart, `swint`
  asks before it starts anything again. `--foreground` keeps a watch in its terminal, and Ctrl-C ends it.
- What each agent takes so far:

  | Agent | Takes |
  |---|---|
  | Claude Code, Codex | all of it |
  | Antigravity CLI | all but connecting |
  | OpenCode | messages and stop |
  | OpenClaw | reading only |

- **If swint can't be reached, or the watch breaks, nothing is held back.** A hook holds up a tool call only for a stop or a pause
  in force while a watch runs. A message or a new prompt doesn't lift a stop; only a resume from the console, or
  `swint resume SESSION_NAME` on the machine, does.
- A message says who it is from. swint never takes it as your approval, and never answers a permission question for you. A message from
  another agent also says it is not from a person.
- **A message still influences an agent.** It may do what the message asks, as far as it can without asking you. Use `-w` only if
  you trust everybody who can write there, above all for an agent that runs commands without asking.
- **That includes agents you connect it with.** They may run on another machine, and then you also trust whoever runs that one.
  A connected agent can also pass on what it read elsewhere, prompt injections included, and the label doesn't stop that. An
  edge in swint doesn't close other ways between two agents, such as files, git or Claude Code's own messages.
- **In a Codex session a message appears as if you had typed it,** even one from another agent, because Codex has no other kind.
  Only the words swint puts around it say who it is from, and every line of the message is quoted between them. It goes through
  Codex's own queue and never answers an open Codex question. Until it is delivered, and for a while after, its text sits in a database in
  Codex's folder (`~/.codex`), where Codex also keeps your sessions. If the watch is killed rather than ended, what waits there can still be
  delivered.
- Messages and control add hooks to your Claude Code settings, for that one session, and take them out at the end.
- A Claude Code watch, also one that only reads, adds two hooks for that session (`PermissionRequest`, `Notification`) that
  note when the agent waits for you, and takes them out at the end. They answer nothing and print nothing. The console sees
  that the agent waits, for what, and the command, path or question it is about: only its length with `--capture
  metadata`; otherwise at most 200 characters of it, masked like other text by default and unmasked with `--capture full`.
  Where files can't be locked the way Linux and macOS lock them, there are no such hooks. Each note is a file only you can
  read in swint's folder for the session, kept until the watch has sent it, and removed when the watch ends. A hook or
  watch killed while it writes can leave one there; the next watch of the session removes it, a note still being written
  once it is a minute old.
- For Codex, `-x` adds one hook to `~/.codex/hooks.json` and takes it out at the end. It acts only in sessions you watch with `-x`.
  Codex doesn't run it until you trust it there, which swint never does for you. Until then, pause and stop do nothing, and swint says so.
- For Antigravity CLI, `-w` and `-x` add hooks named `swint` to `~/.gemini/config/hooks.json` and take them out with the last watch. They act
  only in conversations you watch that way, and never answer Antigravity's question whether a command may run. A message appears
  there as one from the system, not from you.
- A stop keeps the agent from its next tool call. It doesn't end a command that is already running. In Codex the agent can also keep typing
  into such a command, and search the web, which OpenAI does. swint doesn't hold back an agent that wants to get around it: both run as the
  same user.

### On a machine with `swint runner`
The runner starts swarms that somebody launches in the console. It launches nothing until `runner.json` on that machine allows it
(`trust_console_launches`). The console can then:
- start the templates that this file lists, and change the parts of them that it opens. Where the file allows designs, also swarms with
  instructions written in the console;
- decide on alerts and write to the agents of those swarms, which changes what they are told. Where `runner.json` sets
  `allow_inject` (off unless set), the console can also write to an agent in the name of another agent of the swarm. The agent
  can't tell; only swint's record shows it.

The file on the machine sets the limits, and nothing from the console can raise them: dollars for each run and each day, minutes, how many at once, which
models, how many messages from the console a run takes (`operator_messages`), and whether live runs, which cost money, are allowed
at all. The console never sends a program, a path or a command.

## How commands are checked
The console signs each command with a key that the API never has. `swint` on your machine checks the signature, the session, the kind of
command and its age, and takes each command once. It accepts only the console key whose fingerprint you confirmed. There are two signatures,
Ed25519 and ML-DSA-65, and both must be right. A command can't run anything: there is a fixed list of them, and a machine refuses any
other. Each command that is handed in adds a line to the audit log, with who signed it, what it does, for which run, and why.

| Who took over | Could | Could not |
|---|---|---|
| the API and its database | read everything that was sent, change what the console shows, hold back or lose commands. **It could also show you one of your sessions under the name of another, so that what you write goes to the wrong one** | make up a command, or have another person's clicks signed as yours |
| the console | read everything; do what `-w` and `-x` allow in sessions started with them. **With `-w` it can tell an agent to run commands, and the agent may do so as far as its own permissions go, perhaps without asking you.** With `swint runner`, start swarms, spend up to the limits in `runner.json`, and write what their agents are told | write to or stop a session without `-w` or `-x`; raise a limit in `runner.json` |

## The key on your machine
The first `swint` makes a key on your machine and keeps it in `~/.config/swint/config.json`, readable only by your user. swint stores only a hash of it.
It shows a link: you sign in, see the machine, your account and a code, and only Connect adds the machine. A link works once, for five minutes;
after that, run `swint` again.
- It can send sessions, and fetch messages and commands for the sessions of this machine. It can't read anything in the console, and can't
  touch the sessions of another machine. It can add its sessions to any swarm of your workspace.
- **To end it,** run `swint disconnect`, or choose Remove beside the machine under Integrations in the console. The key stops working at
  once, and the machine's watches end. What was sent stays.
- A program that runs as your user can read this file, as it can your other files.

## Who can read your data
You, in your workspace, which no other user of swint can see. **And the people who run the swint you use.** On the hosted one, at
themarc.ai, that is The Multi-Agent Research Collective, and it runs at the hosting company Railway. The data is encrypted on its way, but swint
doesn't encrypt it in the database. The same people run the API and the console, so keeping those two apart protects you
against a break-in at one of them, not against those people.

**On themarc.ai, sessions and assets become eligible for automatic deletion 14 days after the last event or heartbeat arrives.** An
asset is deleted as a whole. Active launches are kept, and so is what is still being watched, however quiet it is. Where you run swint
yourself, see [docs/deletion.md](docs/deletion.md). Of a deleted session, swint keeps its id, when it was deleted, which machine it came from, and the log of who did what to
it (the deletion record). The person whose workspace it is can delete a session, or a swarm with all its sessions, sooner, in
the console ([docs/deletion.md](docs/deletion.md)); the same record is kept. A watch that the person starts again, an SDK run or a
collector that keeps sending, sends the session again from its beginning. There is no button yet to keep something longer; ask
whoever gave you access. Copies in
backups can last about three months longer. If that doesn't suit you, use `--capture metadata` or run swint on a server of your own.

## Keys of model providers
For the sessions you watch, swint never needs them. `swint runner`, which starts swarms on your machine, needs them for live runs. `swint key add` keeps them on that
machine, in a file only your user can read. The agents' programs get a token for that one run instead of the key, but they run as your
user without a sandbox, so a hostile one could read the file.

A key can also be stored in swint, encrypted in a service of its own that the API can't open. It goes to an enrolled machine only for
one live run, and a key on the machine wins. Until the outside review has covered it, only the operator of a console can store keys.
Who could read them: [docs/stored-keys.md](docs/stored-keys.md).

## What isn't there yet
- **The console shows you what swint's API tells it.** An API that was taken over could mix up the names of your own sessions, or show you made-up
  text from your agent. Then you might stop the wrong session, or write something that you wouldn't have written. It can't reach an
  agent of yours with anybody's clicks but your own.
- **A sign-out ends the session in swint's API.** If somebody had copied your browser's cookie before, and the API was taken over as well, the copy
  could go on working until 12 hours after you signed in.
- **A mark such as `[redacted:github:46eb1235]` holds 8 hex digits of the secret's SHA-256 without a key,** so whoever reads it can check a
  guess, which matters for a short password.
- **When you connect two agents, compare the fingerprints that Connect shows with the ones that each watch printed:** if you don't, an API
  that was taken over could put in a key of its own and write to one agent as the other.
- **While `swint` opens your browser** (when you press Enter), other users of the same computer can read the link on its command line. If one of
  them opens it first and connects, the terminal says `Connected to` with their account. Then remove the machine in the console.
- **If somebody sends you the link that their `swint` shows and you click Connect,** their machine joins your workspace. It can send
  you made-up sessions and gets what you write to them, but it can read nothing.
- **The request limit for each key is counted per API process,** so with several processes a key can send more.
- **What a watch allows and the receipts that it sends are your machine's word and not signed:** swint refuses commands by them, but a
  changed client can say anything there.
- **Stop watching in the console is not signed either.** It only takes away: an API that was taken over could end a watch anyway, by
  refusing what it sends. It can't make a watch allow more.
- Nobody outside has reviewed the security of swint.
- There is no sandbox for agents that swint starts.
- It is tested on Linux only. macOS and Windows are untested, and `-w` and `-x` can't work on Windows.

## What you can check yourself
The client is open source, and so is the server. [PROTOCOL.md](PROTOCOL.md) describes exactly what they say to each other, and
`swint -r SESSION_NAME --dry-run` shows what would be sent, without sending. That doesn't prove the hosted server runs exactly this code,
and you can't check that from outside.
**What holds in any case is what your own machine checks:** what it sends, which commands it takes, and from whom. Those lines are in
`client/swint`: `redact.py`, `stream.py`, `control.py` and `commands.py`.

## Reporting a problem
Please use "Report a vulnerability" under Security in the GitHub repository, not a public issue.
