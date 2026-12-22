"""swint: manage and monitor your swarms in real time.

  swint                            connect this machine and add agents to a swarm.
  swint -t SESSION_TYPE -w SESSION_NAME -s SWARM_NAME
                                   add one session to a swarm in one line.
                                     SESSION_TYPE   claude, codex, antigravity, opencode or openclaw
                                     -r             the console can read
                                     -w             it can also send messages (default)
                                     -x             it can also pause and stop
                                     all options:   swint --help-watch
  swint ls [NAME]                  list agents currently managed by swint.
  swint stop [NAME]                stop watching.
  swint edge SOURCE TARGET         connect two agents managed by swint.
  swint send TO [TEXT]             send a message to a connected agent (agents run this).
  swint disconnect                 stop all watches and remove this machine's key.
  swint upgrade                    update swint the same way as the current installation. This restarts watches.

swint connects agents in the background. Read what it can see and do: https://github.com/hhelm10/swint/blob/main/SECURITY.md

More:
  swint SESSION --dry-run          show what would be sent, without sending.
  swint resume SESSION             resume a stopped or paused session.
  swint login                      connect this machine again, or to another server (--url).
  swint login < KEYFILE            connect with a key made by hand.
  swint login --runner < KEYFILE   set the runner's key.
  swint status                     check that the server is reachable.
  swint flush                      resend what couldn't be sent.
  swint import-claude-code PATH    send Claude Code transcripts.
  swint uninstall HARNESS          remove swint from an agent's settings.
  swint contacts ASSISTANT         show a person's pseudonym in an OpenClaw assistant.
  swint mcp                        the MCP server agents use for messages (started by Claude Code or Codex).
  swint runner                     run swarms launched from the console.
  swint key add PROVIDER           store an API key for the runner.

Every command has its own help: swint COMMAND --help. A session named like a command is reached by its id."""

import argparse
import json
import os
import sys
import urllib.error
from pathlib import Path

from . import claude_code, commands, control, keys, login, menu, openclaw, watches
from .client import CONFIG, SPOOL, ServerError, answer, check_url, opener, settings
from .commands import _write
from .connect import cmd_login, transport
from .harnesses import HARNESSES, with_control
from .offsets import Offsets
from .watch import agent_type, can_say, cmd_watch, forget_one, operations, show_all, swarm


def cmd_status(a):
    url, key, ca = settings()
    if not url:
        sys.exit("Not connected. Run `swint`.")
    with opener(ca).open(check_url(url) + "/healthz", timeout=5) as r:
        print(url, answer(r, 10_000))


def cmd_import(a):
    t = transport()
    offsets = Offsets(fresh=a.from_start)
    paths = [Path(p) for p in a.paths]
    if a.follow:
        if len(paths) != 1:
            sys.exit("--follow takes exactly one transcript")
        claude_code.sync(paths[0], t, a.capture, a.role, follow=True, offsets=offsets)
    else:
        for p in paths:
            claude_code.sync(p, t, a.capture, a.role, offsets=offsets)


def lost(commands):
    """The one answer to a first word that means nothing here. It repeats nothing of the line: after a mistyped `swint
    key`, that may be a key."""
    print(f"That is not a command, nor a session on this machine.\n\ncommands: {', '.join(commands)}\n\nsessions:")
    show_all({k: h.sessions() for k, h in HARNESSES.items()})
    sys.exit("\nNothing was sent. See `swint --help`.")


def short_form(argv, watch, commands):
    """`swint [options] SESSION`: what `swint watch` does, for a line that does not begin with a command."""

    def refuse(why=""):
        if why.startswith("argument --allow: that cannot be allowed"):  # says nothing of what was typed
            sys.exit(f"{why}. Nothing was sent.")
        sys.exit("Not understood. Nothing was sent. See `swint --help`.")

    watch.error = refuse  # argparse would print the line again, which may hold a key
    a, rest = watch.parse_known_args(argv)
    if a.session in commands:
        sys.exit(f"`{a.session}` is a command. To watch a session with that name, give its id.")
    if a.session and not any(
        h.find(a.session, h.sessions()) for h in ([HARNESSES[a.type]] if a.type else HARNESSES.values())
    ):
        lost(commands)
    if rest:
        refuse()
    a.fn(a)


def cmd_flush(a):
    from .client import destination

    t = transport()
    here, files = destination(t), sorted(SPOOL.glob("*.json")) if SPOOL.exists() else []
    sent = 0
    for f in files:
        try:
            kept = json.loads(f.read_text())
            body, to = (kept["body"], kept["to"]) if kept.get("spooled") == 1 else (kept, None)
        except (OSError, ValueError, KeyError, AttributeError):  # cut short, or not a batch
            print(f"kept {f}: not readable", file=sys.stderr)
            continue
        if to != here and not a.anywhere:  # only to where it was going: another swint or workspace may not see it
            meant = "was meant for another server or key" if to else "does not say which server it is for"
            print(f"kept {f}: it {meant}. `swint flush --anywhere` sends it to this one.", file=sys.stderr)
            continue
        try:
            ok = t.send(body) is not None
            why = "" if ok else f"rejected with HTTP {t.failed[-1][0]}"
        except ServerError as e:
            ok, why = False, str(e)
        except ConnectionError as e:
            print(f"{e}; stopping", file=sys.stderr)
            break
        if ok:
            f.unlink()
            sent += 1
        else:
            print(f"kept {f}: {why}", file=sys.stderr)
    print(f"Sent {sent} of {len(files)} waiting batches.")
    if sent < len(files):
        sys.exit(1)


def cmd_uninstall(a):
    try:
        h = HARNESSES[a.what]
        h.remove_hooks(None, control.FOLDER, a.settings)
        control.SETUP.unlink(missing_ok=True)
    except (OSError, ValueError) as e:
        sys.exit(str(e))
    print(f"Removed swint's hooks from {a.settings or h.settings_file()} and forgot the console's control key.")


def cmd_contacts(a):
    if a.new_key:
        if a.assistant or a.channel or a.me:
            sys.exit("--new-key applies to all assistants. Use it alone.")
        try:
            openclaw.new_key(openclaw.FOLDER)
        except (RuntimeError, OSError) as e:
            sys.exit(str(e))
        print(
            "Made a new key. Everyone has a new pseudonym from now on, and each assistant and thread starts as a "
            "new run; old and new runs can't be joined. Mark your own ids again with --me."
        )
        return
    found = openclaw.find(a.assistant or "", openclaw.sessions())
    if len(found) != 1 or not a.channel:
        sys.exit("Name the assistant and the channel, for example: swint contacts main --channel telegram")
    if sys.stdin.isatty():
        print(
            f"The person's id on {a.channel}, exactly as OpenClaw knows it. It stays on this machine and is not kept:",
            end=" ",
            flush=True,
        )
    who = sys.stdin.readline().strip()
    if not who:
        sys.exit("No id given.")
    try:
        key, folder = openclaw.secret(openclaw.FOLDER), openclaw.private(openclaw.FOLDER / found[0].name)
        p = openclaw.contact(key, found[0].name, a.channel, who)
        if a.me:
            openclaw.add_mine(folder, p)
    except (RuntimeError, OSError) as e:
        sys.exit(str(e))
    print(f"contact {p}" + (' is you: shown as "owner" in what is sent from now on' if a.me else ""))


def cmd_resume(a):
    found = [h.session_of(p) for h in with_control() for p in h.find(a.session, h.sessions())]
    if len(found) != 1:
        sys.exit(f"{len(found)} sessions match that name or id. Give more of the id.")
    print("Resumed." if control.resume_here(found[0]) else "That session isn't stopped or paused.")


def cmd_mcp(a):
    from . import mcp

    try:
        mcp.serve(a.session or os.environ.get("CLAUDE_CODE_SESSION_ID"), control.FOLDER, fixed=bool(a.session))
    except ValueError as e:
        sys.exit(str(e))


def cmd_key(a):
    from . import runner_config

    try:
        keys.main(a.do, a.provider, a.config or runner_config.SETUP, a.unchecked, a.rest)
    except (OSError, ValueError) as e:
        sys.exit(str(e))


def cmd_changes(a):
    """`swint runner changes RUN`: what the agents of a run changed in their copies of a repository, what was left out,
    and the branch it went to."""
    from . import changes, runner, runner_config  # changes: not for Windows, where the other commands start too

    at = runner_config.FOLDER / "runs" / a.run / "changes" if a.run and runner.RUN.fullmatch(a.run) else None
    agents = sorted(p.name for p in at.iterdir() if (p / "taken.json").is_file()) if at and at.is_dir() else []
    if not agents:
        sys.exit(
            "No changes are kept for that run on this machine." if a.run else "Which run? Use: swint runner changes RUN"
        )
    if len(agents) > 1 and not a.agent:
        sys.exit(f"Which agent? Add --agent with one of: {', '.join(agents)}")
    if a.agent and a.agent not in agents:
        sys.exit(f"That agent changed nothing that is kept here. These did: {', '.join(agents)}")
    try:
        print(changes.show(at / (a.agent or agents[0])))
    except (changes.Cannot, OSError) as e:
        sys.exit(str(e))


def cmd_runner(a):
    if a.do:
        return cmd_changes(a)
    from . import runner, runner_config

    try:
        setup = runner_config.load(a.config or runner_config.SETUP)
        if a.attempt:
            listed = setup.templates.get(a.attempt)
            if not listed:
                sys.exit(f"Not in the config. It lists: {', '.join(setup.templates)}")
            return sys.exit(0 if runner.attempt(listed, json.loads(a.fields), json.loads(a.change)) else 1)
        if a.check:
            for t in setup.templates.values():
                print(
                    f"{t.id} {t.t['version']}: {'live or dry' if t.live else 'dry runs only'}, at most ${t.max_usd} "
                    f"and {t.max_minutes} minutes a run; a launch may change: "
                    f"{', '.join(t.change) or 'only its fields'}"
                )
            if setup.designs:
                d = setup.designs
                print(
                    f"designs from the console: {'live or dry' if d.live else 'dry runs only'}, at most "
                    f"${d.max_usd}, {d.max_minutes} minutes and {d.max_agents} agents a run, with "
                    f"{', '.join(d.models)}"
                )
            print(
                f"{setup.name}: launches from the console are {'ON' if setup.trust else 'off'}; at most "
                f"${setup.max_usd_per_day} in 24 hours, {setup.max_running} at a time"
            )
            if setup.sandbox:
                print(
                    "folders for agents: "
                    f"{', '.join(f'{n} ({access})' for n, access in setup.sandbox.public().items()) or 'none'}; "
                    f"tools: {', '.join(setup.sandbox.tools) or 'none'}"
                )
            for note in setup.live_notes(runner.stored()) + (setup.sandbox.notes() if setup.sandbox else []):
                print(f"note: {note}")
            return
        runner.serve(setup, runner.login())
    except urllib.error.HTTPError as e:
        sys.exit(
            "This key can't run a runner. It needs the runner scope."
            if e.code in (401, 403)
            else "swint refused the name: another key uses it, or this key belongs to a runner with another name."
            if e.code == 409
            else f"swint answered HTTP {e.code}"
        )
    except FileNotFoundError as e:
        sys.exit(f"{e.filename} is missing")
    except (commands.Unsupported, OSError, ValueError, KeyError) as e:
        sys.exit(str(e))


def matching(name, records):
    """The watches that a name, the start of an id, or a run stands for."""
    q = name.strip().casefold()
    exact = [d for d, pid in records if q in (d["name"].casefold(), d["run"].casefold(), d["session"].casefold())]
    return exact or [(d) for d, pid in records if d["session"].casefold().startswith(q) and len(q) >= 4]


def yes(question, force):
    """Whether to go on: -f says yes, and without a terminal nobody can."""
    if force:
        return True
    if not sys.stdin.isatty():
        sys.exit("No one is here to answer. Add -f to go ahead without asking.")
    try:
        return input(f"{question} (y/n) ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def cmd_ls(a):
    records = watches.every()
    if a.name:
        found = matching(a.name, records)
        if not found:
            sys.exit("No watch with that name. `swint ls` lists them.")
        for d in found:
            pid = watches.pid_of(d["run"])
            h = HARNESSES.get(d["kind"])
            print(f"{d['name']}  ({h.TITLE if h else d['kind']}, session {d['session']})")
            print(f"  swarm:           {d.get('swarm_shown') or 'none'}")
            print(f"  the console can: {can_say(d['allow'])}")
            print(f"  sends:           {d['capture']} text")
            print(f"  status:          {watches.state(d, pid)}" + (" (in a terminal)" if d.get("here") else ""))
            if d.get("key"):
                print(f"  its key:         {d['key']}  (compare it when you connect it with another agent)")
            print(f"  log:             {watches.paths(d['run'])[2]}")
        return
    if not records:
        print("Nothing is watched on this machine. Run `swint` to add agents.")
        return
    swarms = list(dict.fromkeys(menu.plain(d["swarm_shown"], 40) for d, _ in records if d.get("swarm_shown")))
    print(f"swarms: {', '.join(swarms) or 'none'}\n\nagents:")
    rows = [
        (
            menu.plain(d["name"], 30),
            HARNESSES[d["kind"]].TITLE if d["kind"] in HARNESSES else d["kind"],
            menu.plain(d.get("swarm_shown") or "-", 24),
            can_say(d["allow"]),
            watches.state(d, pid),
        )
        for d, pid in records
    ]
    head = ("NAME", "AGENT", "SWARM", "THE CONSOLE CAN", "STATUS")
    w = [max(len(r[i]) for r in [head, *rows]) for i in range(4)]
    for r in [head, *rows]:
        print("  " + "  ".join(x.ljust(w[i]) for i, x in enumerate(r[:4])) + "  " + r[4])


def cmd_send(a):
    from . import send

    send.main(a)


def cmd_edge(a):
    from . import edge

    if a.remove and a.one_way:
        sys.exit("-r removes the edge in both directions. Leave out -o.")
    edge.main(a)


def cmd_stop(a):
    records = watches.every()
    if not records:
        print("Nothing is watched on this machine.")
        return
    if a.all:
        chosen = [d for d, _ in records]
    elif a.name:
        chosen = matching(a.name, records)
        if not chosen:
            sys.exit("No watch with that name. `swint ls` lists them.")
    elif len(records) == 1:
        chosen = [records[0][0]]
    elif menu.interactive():
        try:
            runs = menu.Menu(
                "Stop watching", [(d["run"], f"{d['name']}  {watches.state(d, pid)}") for d, pid in records], many=True
            ).pick()
        except KeyboardInterrupt:
            sys.exit("\nNothing was stopped.")
        chosen = [d for d, _ in records if d["run"] in runs]
    else:
        sys.exit("Several watches are running. Give a name, or use --all.")
    names = ", ".join(d["name"] for d in chosen)
    if not yes(f"Stop watching {names}? The agent{'s keep' if len(chosen) > 1 else ' keeps'} running.", a.force):
        sys.exit("Nothing was stopped.")
    for d in chosen:
        if watches.pid_of(d["run"]):
            watches.stop(d["run"])
        else:
            forget_one(d)
        print(f"Stopped watching {d['name']}.")


def cmd_upgrade(a):
    from . import upgrade

    upgrade.main(a, yes)


def cmd_disconnect(a):
    url, key, ca = settings()
    if os.environ.get("SWINT_API_KEY"):
        sys.exit("This machine's key comes from SWINT_API_KEY, which swint can't remove. Unset it.")
    records = watches.every()
    if not key:
        print("This machine is not connected.")
    n = len([1 for _, pid in records if pid])
    also = f" This stops {n} watch{'es' if n != 1 else ''}." if n else ""
    if key and not yes(f"Disconnect this machine?{also} Its key stops working.", a.force):
        sys.exit("Still connected.")
    for d, pid in records:
        if pid:
            watches.stop(d["run"])
        else:
            forget_one(d)
    for h in with_control():
        try:
            h.remove_hooks(None, control.FOLDER)
        except (OSError, ValueError):
            pass
    control.SETUP.unlink(missing_ok=True)
    for f in [*control.FOLDER.glob("*/edge-key.json"), *control.FOLDER.glob("*/edges.json")]:
        f.unlink(missing_ok=True)  # the edges end with the machine's key
    if not key:
        return
    ended = False
    if key.startswith("swint_m"):
        try:
            login.call(url, "/v1/machine/end", {}, key, ca)
            ended = True
        except (OSError, ValueError):
            pass
    had = login.saved()
    # what it had is kept, its key as the one it was: connecting again brings back its sessions with it, also with a key
    # made by hand, which still works
    _write(CONFIG, {**{k: v for k, v in had.items() if k != "key"}, "was": key})
    if ended:
        print("Disconnected. Run `swint` to connect it again.")
    elif key.startswith("swint_m"):
        print(
            "Disconnected here, but swint couldn't be reached to end the key. Remove this machine in the console, "
            "under Integrations."
        )
    else:
        print("Disconnected here. This key was made by hand and works until whoever made it revokes it.")


def _watch_options(sub):
    """The options of `swint watch`, which are also those of `swint SESSION`."""
    s = argparse.ArgumentParser(
        prog="swint",
        usage="swint [-t SESSION_TYPE] [-r] [-w] [-x] [SESSION_NAME] [-s SWARM_NAME] [--allow OP[,OP]] [options]",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Add a session to a swarm and watch it in the background. By default the console can read it and "
        "send it messages, if this machine was connected in the browser; otherwise it can only read. What you "
        "allow ends with the watch. A watch runs until you stop it, the machine restarts, or the console ends it. "
        "Without a session, at a terminal, swint asks for the swarm and the agents.",
        epilog="""examples:
  swint                                  choose a swarm and the agents to add.
  swint -r my-session                    the console can read.
  swint -w my-session -s "My fleet"      it can also send messages; the session joins the swarm "My fleet".
  swint -wx my-session                   it can also pause, resume and stop.
  swint my-session --allow pause         it can read and pause, nothing more.
  swint -t claude -wx "My session" -s "My fleet"
                                         session type, permissions, session and swarm in one line.
  swint -t openclaw main                 an OpenClaw assistant, through the plugin in plugins/openclaw.""",
    )
    s.add_argument("-r", "--read", action="store_true", help="the console can read")
    s.add_argument(
        "-w",
        "--write",
        action="store_true",
        help="it can also send messages, which arrive as if you had typed them, and connect the agent with other "
        "agents, whose messages are marked as theirs. Nothing sent this way approves anything (default)",
    )
    s.add_argument("-x", "--control", action="store_true", help="it can also pause, resume and stop")
    s.add_argument(
        "session",
        nargs="?",
        metavar="SESSION_NAME",
        help="session name, id or the start of an id. Without one, swint lists the sessions",
    )
    s.add_argument(
        "--allow",
        action="append",
        default=[],
        type=operations,
        metavar="OP[,OP]",
        help="allow single operations: message, connect, pause, resume, stop",
    )
    s.add_argument(
        "-s",
        "--swarm",
        type=swarm,
        metavar="SWARM_NAME",
        help="the swarm to add the session to, by name or id. A new name creates a new swarm",
    )
    s.add_argument(
        "-t",
        "--type",
        type=agent_type,
        metavar="SESSION_TYPE",
        help=f"the session type ({', '.join(HARNESSES)}), when a name fits several",
    )
    s.add_argument("--swarm-name", help="a name for the swarm, if it has none yet; -s is then its id")
    s.add_argument("--role", default="agent")
    s.add_argument(
        "--capture",
        choices=["metadata", "redacted", "full"],
        help="how much text is sent: redacted (default), metadata or full. OpenClaw never sends text",
    )
    s.add_argument(
        "--control-key",
        action="append",
        default=[],
        metavar="PIN",
        help="the console's control key (swint-control-v2:...), when nobody is there to confirm it. Repeat for several",
    )
    s.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be sent of the session so far, without sending. Works without a login",
    )
    s.add_argument(
        "--foreground", action="store_true", help="watch in this terminal until Ctrl-C, not in the background"
    )
    s.set_defaults(fn=cmd_watch)
    return s


def _contacts_options(sub):
    """The options of `swint contacts`."""
    s = sub.add_parser(
        "contacts",
        usage="swint contacts ASSISTANT --channel CHANNEL [--me] | --new-key",
        description="Show the pseudonym a person has in an OpenClaw assistant. swint asks for the person's id, or "
        "reads it from standard input; never put it on the command line. Nothing is sent.",
    )
    s.add_argument("assistant", nargs="?")
    s.add_argument("--channel", help="the channel, as OpenClaw names it, such as telegram")
    s.add_argument("--me", action="store_true", help='the id is yours: show it as "owner"')
    s.add_argument(
        "--new-key",
        action="store_true",
        help="give everyone a new pseudonym, in case the old key was seen",
    )
    s.set_defaults(fn=cmd_contacts)
    # argparse would print the line again, with the id in it
    s.error = lambda _: sys.exit("Not understood. See `swint contacts --help`.")


def _key_options(sub):
    """The options of `swint key`."""
    s = sub.add_parser(
        "key",
        usage="swint key add PROVIDER | list | remove PROVIDER [--config FILE] [--unchecked]",
        description=f"Store, list or remove the runner's API keys on this machine. PROVIDER: {', '.join(keys.ABOUT)}. "
        "`add` asks for the key, or reads it from standard input; never put it on the command line.",
    )
    s.add_argument("do", nargs="?", metavar="add|list|remove")
    s.add_argument("provider", nargs="?", metavar="PROVIDER")
    s.add_argument("--config", type=Path, help="the runner's config, if not the default one")
    s.add_argument(
        "--unchecked", action="store_true", help="with add: save the key without checking it with the provider"
    )
    s.set_defaults(fn=cmd_key)
    # argparse would print the line again, with the key in it
    s.error = lambda _: sys.exit(
        "Not understood. See `swint key --help`. If a key was on the command line, it is now in your shell's "
        "history: make a new one."
    )


def _runner_options(sub):
    """The options of `swint runner`."""
    s = sub.add_parser(
        "runner",
        description="Run swarms that an operator launches from the console, from the templates in runner.json. "
        "See docs/runner.md.",
    )
    s.add_argument(
        "do",
        nargs="?",
        choices=["changes"],
        help="changes RUN: show what a run's agents changed in their copies of a repository, and the branch it went "
        "to (unfinished: no run makes such copies yet)",
    )
    s.add_argument("run", nargs="?", metavar="RUN")
    s.add_argument("--agent", help="with changes: which agent")
    s.add_argument(
        "--config", type=Path, help="the runner's config, if not the default one"
    )  # None: runner_config.SETUP
    s.add_argument("--check", action="store_true", help="read the config, show what it allows, and stop")
    s.add_argument(
        "--try", dest="attempt", metavar="TEMPLATE", help="do one dry run of TEMPLATE on this machine, without swint"
    )
    s.add_argument("--fields", default="{}", help="with --try: the template's fields, as JSON")
    s.add_argument("--change", default="{}", help='with --try: changes, as JSON, such as {"types.researcher.n": 3}')
    s.set_defaults(fn=cmd_runner)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    p = argparse.ArgumentParser(prog="swint")
    p.format_help = lambda: __doc__ + "\n"
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser(
        "login",
        description="Connect this machine to swint, in your browser. To use a key made by hand instead, pass it on "
        "standard input: swint login < KEYFILE. Never put a key on the command line, where the shell keeps it.",
    )
    s.add_argument("--url", help=f"the swint server, if not {login.URL}")
    s.add_argument("--console", help="its console, if not at the same address")
    s.add_argument("--ca", help="a CA certificate to trust, for a server with a private one")
    s.add_argument("--runner", action="store_true", help="save the key as the runner's own, apart from this machine's")
    s.set_defaults(fn=cmd_login)
    s = sub.add_parser("status", description="Check that the server is reachable.")
    s.set_defaults(fn=cmd_status)
    s = sub.add_parser("import-claude-code", description="Send Claude Code transcripts.")
    s.add_argument("paths", nargs="+")
    s.add_argument("--follow", action="store_true", help="keep sending new lines (one transcript only)")
    s.add_argument("--from-start", action="store_true", help="send everything again, from the beginning")
    s.add_argument("--role", default="agent")
    s.add_argument(
        "--capture", default="redacted", choices=["metadata", "redacted", "full"], help="how much text is sent"
    )
    s.set_defaults(fn=cmd_import)
    watch = _watch_options(sub)
    s = sub.add_parser("ls", description="List agents currently managed by swint, or show one in detail.")
    s.add_argument("name", nargs="?", metavar="NAME", help="a watch, to show its details")
    s.set_defaults(fn=cmd_ls)
    s = sub.add_parser("stop", description="Stop watching. The agent keeps running.")
    s.add_argument("name", nargs="?", metavar="NAME", help="the watch to stop, when several run")
    s.add_argument("-f", "--force", action="store_true", help="don't ask first")
    s.add_argument("--all", action="store_true", help="stop every watch")
    s.set_defaults(fn=cmd_stop)
    s = sub.add_parser(
        "send",
        description="Send a message to a connected agent. Agents run this. Without TEXT, the message is read from "
        "standard input.",
    )
    s.add_argument("to", metavar="TO")
    s.add_argument("text", nargs="*", metavar="TEXT")
    s.add_argument("--from", dest="sender", metavar="NAME", help="the sending watch, when several are connected to TO")
    s.set_defaults(fn=cmd_send)
    s = sub.add_parser(
        "edge",
        description="Connect two agents managed by swint, so that they can write to each other. You confirm it in the "
        "console.",
    )
    s.add_argument("source", metavar="SOURCE")
    s.add_argument("target", metavar="TARGET")
    s.add_argument(
        "-r", "--remove", action="store_true", help="remove the edge; at once, where one of the agents is watched here"
    )
    s.add_argument("-o", "--one-way", action="store_true", help="only SOURCE can write to TARGET")
    s.add_argument("-s", "--swarm", metavar="SWARM_NAME", help="the swarm, when neither agent is watched here")
    s.set_defaults(fn=cmd_edge)
    s = sub.add_parser("disconnect", description="Stop all watches and remove this machine's key.")
    s.add_argument("-f", "--force", action="store_true", help="don't ask first")
    s.set_defaults(fn=cmd_disconnect)
    s = sub.add_parser(
        "upgrade", description="Update swint the same way as the current installation. This restarts watches."
    )
    s.add_argument("-f", "--force", action="store_true", help="don't ask first")
    s.set_defaults(fn=cmd_upgrade)
    s = sub.add_parser(
        "flush",
        description="Resend what couldn't be sent. Each batch goes only to the server and key it was meant for.",
    )
    s.add_argument("--anywhere", action="store_true", help="also send batches meant for another server or key")
    s.set_defaults(fn=cmd_flush)
    s = sub.add_parser(
        "uninstall",
        description="Remove swint's hooks from an agent's settings, where a killed watch left them, and forget the "
        "console's control key.",
    )
    s.add_argument("what", choices=[k for k, h in HARNESSES.items() if h.TAKES])
    s.add_argument("--settings", type=Path, help="the settings file, if not the default one")
    s.set_defaults(fn=cmd_uninstall)
    _contacts_options(sub)
    s = sub.add_parser("resume", description="Resume a stopped or paused session, from this machine.")
    s.add_argument("session", help="session name, id or the start of an id")
    s.set_defaults(fn=cmd_resume)
    s = sub.add_parser(
        "mcp",
        description="The MCP server agents use to read messages and write to connected agents. Claude Code or Codex "
        "starts it.",
    )
    s.add_argument("--session", help="the session's full id; Claude Code and Codex pass it themselves")
    s.set_defaults(fn=cmd_mcp)
    _key_options(sub)
    _runner_options(sub)
    if argv[:1] in (["-f"], ["--force"]) and argv[1:2] in (["stop"], ["disconnect"], ["upgrade"]):
        argv = [argv[1], argv[0], *argv[2:]]  # -f before the command, as well as after it
    if argv[:1] == ["--help-watch"]:
        watch.print_help()
        return
    if argv[:1] not in (["-h"], ["--help"], *([c] for c in sub.choices)):
        return short_form(argv, watch, sub.choices)
    a, rest = p.parse_known_args(argv)
    a.rest = rest
    if a.rest and a.cmd != "key":  # what is too much for `swint key` may be a key, which argparse would print
        p.error(f"unrecognized arguments: {' '.join(a.rest)}")
    a.fn(a)


if __name__ == "__main__":
    main()
