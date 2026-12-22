"""swint's MCP server (`swint mcp`), added to Codex so that a watched Codex agent can write to the agents it is
connected with: Codex runs it outside its sandbox, which keeps `swint send` from writing. Other agents use `swint send`.
Added for the person's own user, as `codex mcp add` does; a session that runs already gets the tools when it is
started again."""

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

which = shutil.which  # tests put something else here
PROGRAM = {"codex": "codex"}
NAME = "swint"


def command():
    """How the harness starts `swint mcp`: this swint, by its whole path where it has one, so that PATH doesn't matter."""
    here = Path(sys.executable).parent / "swint"
    return [str(here) if here.is_file() else "swint", "mcp"]


def _for_shell(args):
    """The command as a person would type it, so that a path with spaces stays one word."""
    return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)


def _run(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=30, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _codex_has():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        text = (home / "config.toml").read_text()
    except OSError:
        return False
    return any(line.strip() in (f"[mcp_servers.{NAME}]", f'[mcp_servers."{NAME}"]') for line in text.splitlines())


def add_for(kind):
    """("there" | "added" | "by hand", the command for the person) for a harness that takes MCP servers, or None."""
    program = PROGRAM.get(kind)
    if not program:
        return None
    start = _for_shell(command())
    by_hand = (
        f"claude mcp add --scope user {NAME} -- {start}" if program == "claude" else f"codex mcp add {NAME} -- {start}"
    )
    exe = which(program)
    if not exe:
        return "by hand", by_hand
    if program == "claude":
        if _run([exe, "mcp", "get", NAME]):
            return "there", by_hand
        ok = _run([exe, "mcp", "add", "--scope", "user", NAME, "--", *command()])
    else:
        if _codex_has():
            return "there", by_hand
        ok = _run([exe, "mcp", "add", NAME, "--", *command()])
    return ("added" if ok else "by hand"), by_hand


def steps(kind, session):
    """(done, to do) lines for the checklist."""
    said = add_for(kind)
    if not said or said[0] == "there":
        return [], []
    if said[0] == "by hand":
        return [], [f"To let it write to other agents, add swint's tools to Codex:\n    {said[1]}"]
    return (
        ["Added swint's tools to Codex, so it can write to other agents."],
        [f"A running session gets them after a restart. Quit it, then run\n    codex resume {session}"],
    )
