"""Who an agent reached: other agents' sessions named in the shell commands it ran.

Only commands that were really made are read, never their output, and nothing is ever executed or looked up on the
network. A command is untrusted text: what cannot be read plainly (a target in a loop variable, say) gives no edge
rather than a guess."""

import os
import re
import shlex
import socket
from pathlib import Path

from .redact import redact_text
from .stream import event_id

DEPTH, LONGEST, MOST = 4, 100_000, 20  # nesting, command length and edges per call
SENDS = {"send-keys", "send", "paste-buffer", "pasteb"}
READS = {"capture-pane", "capturep", "pipe-pane", "pipep"}
SHELLS = {"bash", "sh", "zsh", "dash"}
PREFIX = {
    "sudo",
    "timeout",
    "env",
    "nohup",
    "exec",
    "command",
    "time",
    "if",
    "then",
    "else",
    "elif",
    "do",
    "while",
    "until",
    "!",
    "{",
}
SSH_VALUE, TMUX_VALUE = set("bcDEeFIiJLlmOopQRSWw"), set("LSfcT")
# a key press is not a message
KEY = re.compile(r"(?i)(enter|escape|space|tab|bspace|up|down|left|right|home|end|[cms]-.+)")
ASSIGN = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)
HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1([^\n]*)\n(.*?)(?:^[ \t]*\2[ \t]*$|\Z)", re.S | re.M)
OPS = ";|&()\n<>"


def aliases(path=None):
    """Plain `Host name` / `HostName address` pairs of the user's ssh configuration."""
    out, names = {}, []
    try:
        lines = Path(path or Path.home() / ".ssh" / "config").read_text(errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        k, _, v = line.strip().replace("=", " ", 1).partition(" ")
        if k.lower() in ("host", "match"):
            names = v.split() if k.lower() == "host" else []
        elif k.lower() == "hostname":
            for n in names:
                if not set(n) & set("*?!"):
                    out.setdefault(n, v.strip())
    return out


def addresses():
    """This machine's own address, by which the commands of other agents reach it."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:  # connecting a datagram socket sends nothing
            s.connect(("10.255.255.255", 9))
            return [a for a in [s.getsockname()[0]] if not a.startswith("127.")]
    except OSError:
        return []


def reached(command, known, ts, agent_id, seed, evidence):
    """The edges of one command, ready to be sent. `seed` is the same each time the command is read, and `evidence` is
    the event that shows it."""
    return [
        {
            "id": event_id(ts, seed, f"edge:{kind}:{host}:{name}"),
            "ts": ts.isoformat(),
            "kind": kind,
            "agent_id": agent_id,
            "host": host and redact_text(host)[:255],
            "session": name and redact_text(name)[:255],
            "via": via,
            "evidence": evidence,
        }
        for kind, host, name, via in of_command(command, known)
    ]


def _options(words, with_value):
    """(options, rest): getopt-style short options, up to the first word that is none."""
    opts, i = {}, 0
    while i < len(words) and len(words[i]) > 1 and words[i][0] == "-":
        w = words[i]
        i += 1
        if w == "--":
            break
        for j, ch in enumerate(w[1:], 2):
            if ch in with_value:
                opts[ch] = w[j:] or (words[i] if i < len(words) else "")
                i += not w[j:]
                break
            opts[ch] = ""
    return opts, words[i:]


def _tmux(words, host):
    _, words = _options(words, TMUX_VALUE)
    if not words or words[0] not in SENDS | READS:
        return
    sends = words[0] in SENDS
    opts, rest = _options(words[1:], set("tNbsSE") if sends else set("tbSE"))
    if words[0] in ("send-keys", "send") and "l" not in opts and all(KEY.fullmatch(w) for w in rest):
        return
    name = re.split(r"[:.]", opts.get("t", "").lstrip("="))[0]
    if name and name[0] not in "%@${" and "$" not in name:
        yield ("messages" if sends else "observes", host, name, f"tmux {words[0]}")


def _ssh(words, body, known, env, depth):
    opts, rest = _options(words, SSH_VALUE)
    if not rest:
        return
    to = re.sub(r"^ssh://", "", rest[0]).rpartition("@")[2].split("/")[0]
    more, rest = _options(rest[1:], SSH_VALUE)
    if not to or "$" in to or {"O", "Q"} & {*opts, *more}:
        return
    to = known.get(to, to)
    script = " ".join(rest).strip()
    if body and (not script or os.path.basename(script.split()[0]) in SHELLS):
        script = body
    inner = list(_script(script, to, known, env, depth + 1))
    yield from inner or [("observes", to, None, "ssh")]


def _script(text, host, known, env, depth):
    if depth > DEPTH or len(text) > LONGEST:
        return
    bodies, env = [], dict(env)

    def cut(m):
        bodies.append(m[4])
        return f"<< {m[2]}{m[3]}\n"

    lexer = shlex.shlex(HEREDOC.sub(cut, text.replace("\\\n", " ")), posix=True, punctuation_chars=OPS)
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    try:
        tokens = list(lexer)
    except ValueError:  # a quote that never closes
        return
    commands, body, skip = [([], [])], 0, False
    for t in tokens:
        if t and not t.strip(OPS):
            if "<" in t or ">" in t:
                skip = True
                if t.startswith("<<") and body < len(bodies):
                    commands[-1][1].append(bodies[body])
                    body += 1
            else:
                commands.append(([], []))
                skip = False
        elif skip:
            skip = False
        else:
            commands[-1][0].append(t)
    for words, given in commands:
        words = [re.sub(r"\$\{?([A-Za-z_]\w*)\}?", lambda m: env.get(m[1], m[0]), w) for w in words]
        while words:
            m = ASSIGN.fullmatch(words[0])
            if m:
                if "$(" in m[2]:
                    yield from _script(m[2][m[2].index("$(") + 2 :].rstrip(")"), host, known, env, depth + 1)
                elif "$" not in m[2]:
                    env[m[1]] = m[2]
            elif words[0] not in PREFIX:
                break
            elif words[0] in ("timeout", "sudo", "env"):
                _, rest = _options(
                    words[1:],
                    set("ks") if words[0] == "timeout" else set("ugCDhpRTU") if words[0] == "sudo" else set("uC"),
                )
                words = [None, *(rest[1:] if words[0] == "timeout" else rest)]
            words = words[1:]
        if not words:
            continue
        name = os.path.basename(words[0])
        if name == "ssh":
            yield from _ssh(words[1:], given and given[0], known, env, depth)
        elif name == "tmux":
            yield from _tmux(words[1:], host)
        elif name in SHELLS:
            opts, rest = _options(words[1:], set("oO"))
            if "c" in opts and rest:
                yield from _script(rest[0], host, known, env, depth + 1)
        else:
            for w in words[1:]:
                if "$(" in w:
                    yield from _script(w[w.index("$(") + 2 :].rpartition(")")[0], host, known, env, depth + 1)


def of_command(command, known=None):
    """[(kind, host or None for this machine, tmux session or None, how)], each once, for one shell command."""
    if not isinstance(command, str) or not ("tmux" in command or "ssh" in command):
        return []
    out = {}
    for kind, host, name, via in _script(command, None, aliases() if known is None else known, {}, 0):
        out.setdefault((kind, host and host[:200], name and name[:200]), via)
        if len(out) >= MOST:
            break
    return [(*k, via) for k, via in out.items()]
