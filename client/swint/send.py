"""`swint send TO [TEXT]`: an agent writes to another agent that a person connected it with, from its own shell. The
watch of its session signs and sends it, as for the tool of `swint mcp`. Without TEXT, it is read from stdin."""

import json
import os
import sys

from . import control, links, watches

SESSION_VARS = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID")


def links_of(session):
    try:
        return json.loads((control.FOLDER / session / "links.json").read_text())["links"]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def sender(to, given=None):
    """The session that writes: the one named, the one this runs in, or the only one here that can write to `to`."""
    mine = [d for d, pid in watches.every() if pid and "connect" in d.get("allow", [])]
    if given:
        q = given.casefold()
        fit = [d for d in mine if q in (d["name"].casefold(), d["run"].casefold(), d["session"].casefold())]
        if len(fit) != 1:
            sys.exit(f"No single watch here that allows connections is called {given}.")
        return fit[0]["session"]
    here = {os.environ.get(v) for v in SESSION_VARS} - {None, ""}
    for d in mine:
        if d["session"] in here:
            return d["session"]
    q = to.casefold()
    fit = [
        d
        for d in mine
        if any(x.get("out") and q in (str(x.get("name", "")).casefold(), x.get("run")) for x in links_of(d["session"]))
    ]
    if len(fit) == 1:
        return fit[0]["session"]
    if not fit:
        sys.exit(f"No session watched here is connected to {to}.")
    sys.exit(
        f"Several sessions here are connected to {to}. Add --from with one of: {', '.join(d['name'] for d in fit)}"
    )


def main(a):
    text = " ".join(a.text) if a.text else sys.stdin.read()
    if not text.strip():
        sys.exit("Nothing to send.")
    says, sent = links.ask(control.FOLDER / sender(a.to, a.sender), a.to, text)
    print(says)
    if not sent:
        sys.exit(1)
