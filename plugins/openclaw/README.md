# swint for OpenClaw

A small plugin that lets [swint](../../README.md) show what your [OpenClaw](https://github.com/openclaw/openclaw) assistant does. **It only reads, and it never passes on text.** Nothing is sent from here: the plugin writes to a folder on your machine, and `swint watch` beside it does the sending.

## Use it
1. Install [swint's client](../../client/README.md) on the machine where OpenClaw runs, as the same user, and log in with a key that may send (`ingest`).
2. Copy this folder there and name it in OpenClaw's settings (`~/.openclaw/openclaw.json`). If `plugins.allow` has a list already, add to it:

        "plugins": {
          "load": { "paths": ["/path/to/plugins/openclaw"] },
          "allow": ["swint"],
          "entries": { "swint": { "enabled": true } }
        }

3. OpenClaw restarts its gateway when the settings change. Then start the watch, with the name of your assistant, often `main`:

        swint -t openclaw main

It says whether the plugin answers. Ctrl-C ends the watch; the assistant goes on. The console can only read for now.

## What it writes
- A message came in: when, on which channel, a range of its length (such as "51-200"), the number of files, and a pseudonym for who sent it.
- The assistant wrote a text: when, and a range of its length. Written does not mean sent.
- A message was sent or failed, where OpenClaw reports it. Not every channel does, so sent messages may be missing.
- Tool calls and model calls: which tool or model, how long, whether it failed, and ranges for the size of input and output.
- Threads and subagents start and end, a person stops a run, OpenClaw starts and stops.

**It never writes** text, names, phone numbers, chat ids, file names, tool arguments, results or error messages. This goes for its log too.

**Incognito threads leave nothing,** and their subagents don't either. If the plugin can't tell whether a thread is incognito, it leaves the event out.

## The folder
`~/.local/state/swint/openclaw`, or `folder` in the plugin's settings. Only you can read it. The plugin writes to it only while a watch is running, and stops at about 50 MB if nothing is fetched.
`pseudonym.key` in it turns contacts into pseudonyms. Keep it to yourself: whoever has it can test whether a phone number belongs to a pseudonym.

## Who is who
A person has one pseudonym per assistant and channel. swint never learns who is behind it, but you can look it up on your machine. This asks for the person's id, exactly as OpenClaw knows it, and prints the pseudonym. The id is not kept:

    swint contacts main --channel telegram
    swint contacts main --channel telegram --me       the id is your own: it shows as "owner"
    swint contacts --new-key                          new pseudonyms for everybody, if somebody saw the key

## How it works, and what it misses
    OpenClaw ─ plugin ──── folder ──── swint watch ──── API ──── console
               writes facts             redacts, sends

The plugin holds no key and opens no network connection. It uses Node's standard library and OpenClaw's plugin interface only, and
it registers no hook that could change a reply. Each thread is a run in swint, each subagent an agent in it, and the assistant a swarm.
- **Sent messages can be missing.** Not every channel reports a sent message, and OpenClaw often reports one without its thread, so the
  plugin can't tell that it wasn't incognito, and leaves it out. A message that a tool sends its own way, such as OpenClaw's `message`
  tool or mail from a shell command, shows only as a tool call.
- **The last events can be lost** if OpenClaw crashes, because hooks are not a queue that lasts. The plugin numbers its lines, and the
  watch reports a gap.
- **An incognito thread leaves nothing of its own,** but if it makes the assistant write in an ordinary thread, that thread is recorded
  like any other.

## Not a security boundary
The plugin runs inside OpenClaw, as the same user. It shows what an assistant does. It can't hold back one that tries to hide.

## Versions and tests
Tested with OpenClaw `2026.12.15`. In another version it works too, but says in OpenClaw's log that it isn't tested there. It needs no packages besides OpenClaw.

    npm test          needs Node 24.16 or later, and neither OpenClaw nor an account
