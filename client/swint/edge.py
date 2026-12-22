"""`swint edge [-r] [-o] SOURCE TARGET`: connects two watched agents of one swarm so that they can write to each other, or
takes that away. Only the console can sign a connection (PROTOCOL.md, section 8), so this opens it with both agents
filled in, and the person confirms there. Where one of the two is watched on this machine, it waits until its watch has
the connection, or no longer has it."""

import json
import re
import sys
import time
import urllib.error
import urllib.parse

from . import control, login, menu, terminal, tools, watches
from .watch import SWARM_ID, connected, console_link, transport

LEAVE = 30  # seconds for a watch here to remove an edge
WAIT = 600  # seconds


def mine(name, records):
    """The watch on this machine that a name or run stands for, or None. Ends the program if several do."""
    q = name.strip().casefold()
    fit = [d for d, _ in records if q in (d["name"].casefold(), d["run"].casefold(), d["session"].casefold())]
    if len({d["run"] for d in fit}) > 1:
        sys.exit(f"{len(fit)} watches here are called {name}. Give the run id instead (`swint ls {name}` shows it).")
    return fit[0] if fit else None


def swarm_of(a, here):
    """The id of the swarm that the two agents are in."""
    local = {d.get("swarm") for d in here}
    if None in local or "" in local:
        d = next(d for d in here if not d.get("swarm"))
        sys.exit(f"{d['name']} isn't in a swarm, so it can't be connected. Start its watch again with -s SWARM_NAME.")
    if len(local) > 1:
        sys.exit("The two agents are in different swarms. An edge connects agents of one swarm.")
    if a.swarm:
        said = transport().ask("/v1/swarms/find", {"name": a.swarm})
        ids = [x for x in said.get("ids") or [] if isinstance(x, str) and re.fullmatch(SWARM_ID, x)]
        if len(ids) != 1:
            sys.exit(
                f"No single swarm is called {a.swarm}." + (f" Give its id, one of: {', '.join(ids)}" if ids else "")
            )
        if local and ids[0] not in local:
            sys.exit(f"{here[0]['name']} isn't in {a.swarm}.")
        return ids[0]
    if local:
        return local.pop()
    offered = [x for x in connected() or [] if isinstance(x, dict) and re.fullmatch(SWARM_ID, str(x.get("id")))]
    if len(offered) == 1:
        return offered[0]["id"]
    if not offered:
        sys.exit(
            "Neither agent is watched on this machine, and swint lists no swarm for them. Give it with -s SWARM_NAME."
        )
    if not menu.interactive():
        sys.exit("Neither agent is watched on this machine. Give the swarm with -s SWARM_NAME.")
    try:
        return menu.Menu("Swarm", [(x["id"], menu.plain(x.get("name") or x["id"])) for x in offered]).pick()
    except KeyboardInterrupt:
        sys.exit("\nNothing was changed.")


def link_to(swarm, a):
    """The console's page of the swarm, with the edge filled in."""
    page = console_link(swarm)
    if not page or "/s/" not in page:
        sys.exit("This swint can't open an edge in the console yet. Connect the two agents there, on the swarm's map.")
    ask = {"edge": "remove" if a.remove else "add", "from": a.source, "to": a.target}
    if not a.remove:
        ask["ways"] = "one" if a.one_way else "both"
    return f"{page}?{urllib.parse.urlencode(ask)}"


def links_of(d):
    """What the watch of `d` has now, or None where it doesn't say (it doesn't allow connect, or is older)."""
    try:
        return json.loads((control.FOLDER / d["session"] / "links.json").read_text())["links"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def remove_here(a, src, dst):
    """Removes the edge through a watch on this machine, where one side has one: taking a connection away needs no
    console. False where neither side is watched here."""
    for d, other in ((src, a.target), (dst, a.source)):
        now = links_of(d) if d else None
        if now is None:
            continue
        runs = {x["run"] for x in now if other.casefold() in (str(x.get("name", "")).casefold(), x.get("run"))}
        if not runs:
            print(f"{a.source} and {a.target} are not connected.")
            return True
        for run in runs:
            control._write(control.FOLDER / d["session"] / "leave.json", {"run": run})
        end = time.monotonic() + LEAVE
        while time.monotonic() < end:
            if not {x["run"] for x in links_of(d) or []} & runs:
                print(f"✓ Removed the edge between {a.source} and {a.target}")
                return True
            time.sleep(0.25)
        print(f"○ {d['name']}'s watch hasn't removed it yet. `swint ls` shows whether it runs.")
        return True
    return False


def done(a, src, dst):
    """Whether a watch on this machine has what was asked for: None where neither can tell."""
    for d, other, out in ((src, dst, True), (dst, src, False)):
        if not d:
            continue
        now = links_of(d)
        if now is None:
            continue
        name = (other or {}).get("run") or None
        to = [
            x
            for x in now
            if (
                x.get("run") == name
                if name
                else str(x.get("name", "")).casefold() == (a.target if out else a.source).casefold()
            )
        ]
        if a.remove:
            return not to
        way = "out" if out else "in"
        return any(x.get(way) and (a.one_way or (x.get("in") and x.get("out"))) for x in to)
    return None


def main(a):
    records = watches.every()
    src, dst = mine(a.source, records), mine(a.target, records)
    if src and dst and src["run"] == dst["run"]:
        sys.exit("An agent can't be connected with itself.")
    here = [d for d in (src, dst) if d]
    for d in here:
        if "connect" not in d.get("allow", []):
            sys.exit(f"{d['name']}'s watch doesn't allow connections. Start it again with -w.")
    if a.remove and remove_here(a, src, dst):
        return
    try:
        swarm = swarm_of(a, here)
        link = link_to(swarm, a)
    except (urllib.error.HTTPError, OSError) as e:
        sys.exit(f"swint could not be asked: {getattr(e, 'code', None) or type(e).__name__}")
    for d in here if not a.remove else ():  # a Codex agent writes through swint's MCP server
        done_, todo = tools.steps(d["kind"], d["session"])
        for line in done_:
            print(f"✓ {d['name']}: {line}")
        for line in todo:
            print(f"○ {d['name']}: {line}")
    if done(a, src, dst):
        print(f"{a.source} and {a.target} are {'not connected' if a.remove else 'already connected'}.")
        return
    arrow = "→" if a.one_way else "↔"
    what = (
        f"Remove the edge between {a.source} and {a.target}"
        if a.remove
        else f"Add the edge {a.source} {arrow} {a.target}"
    )
    print(f"{what}. Confirm in the console:\n\n{link}\n")
    if not a.remove:
        for d in here:
            if d.get("key"):
                print(f"{d['name']}'s key: {d['key']} (the console shows the same)")
    can_open, tell = login.at_a_screen(), done(a, src, dst) is not None
    with terminal.keys() as keys:
        if keys:
            print("Press Enter to open it, or c to copy it." + ("" if tell else " q ends"))
        if tell:
            print("Waiting for the console…")
        end = time.monotonic() + WAIT
        try:
            while time.monotonic() < end:
                if tell and done(a, src, dst):
                    print(f"✓ {'Removed' if a.remove else 'Connected'}")
                    return
                if not keys and not tell:
                    return
                pressed = keys.read(0.5).lower()
                if "c" in pressed:
                    print(terminal.copy(link))
                elif can_open and ("\n" in pressed or "\r" in pressed):
                    print("Opening it in your browser." if login.browse(link) else "No browser opened. Copy the link.")
                elif "q" in pressed and not tell:
                    return
        except KeyboardInterrupt:
            pass
    if tell:
        print("○ Not confirmed yet. The link still works.")
