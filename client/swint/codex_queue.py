"""Messages for a Codex session that a person has open, through Codex's own queue.

An open session looks at its queue by itself, every 10 seconds at most. If it is idle it begins a turn with the message,
and if it is at work the message waits for the end of that turn. After the person interrupted it, the message waits
until they have written there again.

This starts `codex app-server` for a moment and talks to it over its standard input. `codex queue --message TEXT` does
the same, but there the text would stand in the list of processes, for every user of the machine to read. Codex keeps
what is queued in a database of its own."""

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

# The id that swint gives a message in the queue: TAG and then the id of its command. Codex writes it beside the message
# when it hands it over. Clients of Codex choose their own ids, and some of them look like swint's ids without the tag.
TAG = "swint-"


def ours(client_id):
    """The id of swint's command for an id in the queue. One without the tag is from a version of swint before it."""
    return client_id[len(TAG) :] if isinstance(client_id, str) and client_id.startswith(TAG) else client_id


from . import __version__

FIRST = (0, 160, 0)  # the first version this was tested with; 0.145.0 has no queue
# We only need the queue. With the person's login it would also renew that login, which works once for each saved token:
# a visit that is cut short then, or at the same moment as their own Codex, could sign them out. So it sees no login,
# loads no plugins, and takes no part in remote control, which would otherwise be asked for.
QUIET = ("-c", 'cli_auth_credentials_store="ephemeral"', "-c", "features.plugins=false")
ENV = {"CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED": "1"}
PATIENCE = 20  # seconds for all that one visit does


class Refused(ValueError):
    """Codex can't do it, with the reason in plain words."""


def program():
    """Where Codex is, if it is new enough to have a queue."""
    path = shutil.which("codex")
    if not path:
        raise Refused("The command `codex` wasn't found. Messages reach a session only through it.")
    try:
        said = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=PATIENCE, stdin=subprocess.DEVNULL
        ).stdout
    except (OSError, subprocess.SubprocessError) as e:
        raise Refused(f"`codex --version` did not work ({type(e).__name__})") from None
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", said)
    if not m or tuple(map(int, m.groups())) < FIRST:
        raise Refused(
            f"Messages need Codex {'.'.join(map(str, FIRST))} or newer; this is "
            f"{m[0] if m else 'an unknown version'}. Update it with `codex update`, then open the session again."
        )
    return path


class Visit:
    """One conversation with `codex app-server`, for a `with` statement."""

    def __init__(self, path):
        self.path, self.n, self.end = path, 0, time.monotonic() + PATIENCE

    def __enter__(self):
        self.p = subprocess.Popen(
            [self.path, *QUIET, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=Path.home(),
            env={**os.environ, **ENV},
        )
        self.lines = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        try:
            self.ask(
                "initialize",
                clientInfo={"name": "swint", "title": "swint", "version": __version__},
                capabilities={"experimentalApi": True},
            )
            self._say({"method": "initialized"})
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        try:
            self.p.stdin.close()  # it ends by itself then
            self.p.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            self.p.kill()
            self.p.wait()

    def _read(self):
        for line in self.p.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def _say(self, message):
        self.p.stdin.write(json.dumps(message).encode() + b"\n")
        self.p.stdin.flush()

    def ask(self, method, **params):
        self.n += 1
        self._say({"id": self.n, "method": method, "params": params})
        while True:
            try:
                line = self.lines.get(timeout=max(0.01, self.end - time.monotonic()))
            except queue.Empty:
                raise TimeoutError("Codex did not answer") from None
            if line is None:
                raise ConnectionError("Codex ended before it answered")
            d = json.loads(line)
            if d.get("id") != self.n or "method" in d:  # something it tells everybody
                continue
            if "error" in d:
                raise Refused(f"Codex refused it: {str(d['error'].get('message'))[:200]}")
            return d["result"]

    def waiting(self, thread):
        """What is in the thread's queue: the id we gave a message -> Codex's own for it."""
        found, after = {}, None
        while True:
            r = self.ask("thread/queue/list", threadId=thread, **({"cursor": after} if after else {}))
            found.update((ours(x["clientUserMessageId"]), x["id"]) for x in r["data"])
            after = r.get("nextCursor")
            if not after:
                return found


def push(thread, id, text):
    """Puts a message into the thread's queue. Once is enough, however often it is asked."""
    with Visit(program()) as codex:
        if id not in codex.waiting(thread):
            codex.ask(
                "thread/queue/add",
                threadId=thread,
                clientUserMessageId=TAG + id,
                input=[{"type": "text", "text": text, "text_elements": []}],
            )


def withdraw(thread, ids):
    """Takes messages back that the session has not been given yet. Returns the ids of those."""
    with Visit(program()) as codex:
        queued = codex.waiting(thread)
        return {
            id
            for id in ids
            if id in queued
            and codex.ask("thread/queue/delete", threadId=thread, queuedSubmissionId=queued[id])["deleted"]
        }
