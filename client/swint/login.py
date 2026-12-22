"""Connecting this machine to swint with one click. PROTOCOL.md, section 1, describes it to the byte.

The key is made here, and swint only gets its hash. A person confirms on a page of the console. The link to that page
carries a secret that swint never sees. With it, the terminal and the page each prove to the other what they say."""

import base64
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import ssl
import struct
import sys
import time
import urllib.error
import urllib.request
import webbrowser

from . import client, control, terminal
from .commands import _write

URL = "https://themarc.ai/api"
ABOUT = "https://github.com/hhelm10/swint/blob/main/SECURITY.md"  # the one place in the client that names it
SIGNS = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
PIN = re.compile(r"swint-control-v2:[0-9a-f]{64}")
EVERY = 2  # seconds between two looks for the answer


class Failed(Exception):
    """Why this machine was not connected, as the person reads it."""


class Expired(Failed):
    pass


def b64u(x):
    return base64.urlsafe_b64encode(x).rstrip(b"=").decode()


def unb64u(s):
    if not re.fullmatch(r"[A-Za-z0-9_-]*", s):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def message(label, *fields):
    """Each field with its length in front, so that no two lists of fields give the same message."""
    parts = [x if isinstance(x, bytes) else x.encode() for x in (label, *fields)]
    return b"".join(struct.pack(">I", len(x)) + x for x in parts)


def proof(secret, label, *fields):
    return b64u(hmac.new(secret, message(label, *fields), hashlib.sha256).digest())


class Attempt:
    """One link: the new key, the code that the person compares, and the secret that only the link has."""

    def __init__(self):
        secret = b64u(secrets.token_bytes(32))
        self.prefix, self.sha256 = "m" + secrets.token_hex(8), hashlib.sha256(secret.encode()).hexdigest()
        self.key = f"swint_{self.prefix}_{secret}"
        self.code = "-".join("".join(secrets.choice(SIGNS) for _ in range(4)) for _ in range(2))
        self.k = secrets.token_bytes(16)

    def body(self, machine, user, runs=()):
        said = proof(self.k, "swint-connect-v1 terminal", self.code, self.prefix, self.sha256, machine, user)
        return {
            "machine": machine,
            "user": user,
            "client": version(),
            "code": self.code,
            "prefix": self.prefix,
            "sha256": self.sha256,
            "proof": said,
            **({"runs": list(runs)} if runs else {}),
        }

    def link(self, console):
        return f"{console}/connect#{self.code}.{b64u(self.k)}"

    def check(self, answer):
        """What the page said, once it is known that it was the page."""
        try:
            said = unb64u(answer["said"])
            right = proof(self.k, "swint-connect-v1 page", self.code, self.prefix, self.sha256, said)
            if not hmac.compare_digest(right.encode(), str(answer["proof"]).encode()):
                raise ValueError("wrong proof")
            d = json.loads(said)
            ok = (
                isinstance(d, dict)
                and set(d) == {"v", "account", "project", "pins"}
                and d["v"] == 1
                and isinstance(d["pins"], list)
            )
            if (
                not ok
                or not all(isinstance(x, str) for x in (d["account"], d["project"], *d["pins"]))
                or not all(PIN.fullmatch(x) for x in d["pins"])
            ):
                raise ValueError("not understood")
            return d
        except (KeyError, TypeError, ValueError):
            raise Failed("The answer didn't come from the page opened here, so nothing was saved.") from None

    @staticmethod
    def agree(d, by):
        """Whoever has the link can sign any name as the page. swint knows whose click it was, but not the link's
        secret. So both must say the same."""
        if not isinstance(by, dict):
            raise Failed(
                "This swint server is too old for this client: it doesn't say who confirmed, so nothing was saved. "
                "Use `swint login --url URL < KEYFILE`."
            )
        if (by.get("account"), by.get("project")) != (d["account"], d["project"]):
            raise Failed(
                "The page named another account or workspace than the one swint saw confirm, so nothing was "
                "saved. Someone else may have used the link. Try again, and show the link to no one."
            )


def version():
    from . import __version__

    return __version__


def shown(text, most=64):
    """A name that this machine gives itself: printable, and not empty."""
    return "".join(c for c in text if c.isprintable())[:most].strip() or "unnamed"


def who():
    try:
        user = getpass.getuser()
    except (KeyError, OSError):  # no name for this user's number, as in some containers
        user = f"user {os.getuid()}"
    return shown(socket.gethostname()), shown(user)


def console_of(url):
    """The console that belongs to an API: from the address the person trusts, never from an answer."""
    if not url.endswith("/api"):
        raise Failed(
            "This address has no console next to it. Give it with --console, or use `swint login --url URL < KEYFILE`."
        )
    return url[: -len("/api")] + "/console"


def call(url, path, body, key=None, ca=None):
    headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {key}"} if key else {})}
    req = urllib.request.Request(client.check_url(url) + path, json.dumps(body).encode(), headers)
    with client.opener(ca).open(req, timeout=10) as r:
        return client.answer(r)


def at_a_screen():
    """Whether a browser can open in front of this person. Over SSH it would open on the wrong machine, or in the
    terminal."""
    return not terminal.over_ssh() and bool(
        sys.platform in ("darwin", "win32") or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )


def browse(link):
    try:
        return at_a_screen() and webbrowser.open(link)
    except (webbrowser.Error, OSError):
        return False


def ask(url, old, runs, ca):
    """A new attempt that swint has taken."""
    for _ in range(3):
        a = Attempt()
        try:
            r = call(url, "/v1/connect", a.body(*who(), runs if old else ()), old, ca)
            left = r.get("expires_in") if isinstance(r, dict) else None
            if isinstance(left, bool) or not isinstance(left, (int, float)) or not 0 < left < float("inf"):
                raise Failed("swint's answer wasn't understood. Try again later.")
            return a, time.monotonic() + min(float(left), 600)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                raise Failed("Too many attempts from this address. Try again in a minute.") from None
            if e.code == 404:
                raise Failed(
                    "This swint server can't connect machines by link yet. Use `swint login --url URL < KEYFILE`."
                ) from None
            if e.code != 409:  # 409: the code is taken, so make another
                raise Failed(f"swint answered HTTP {e.code}") from None
        except urllib.error.URLError as e:
            if not isinstance(e.reason, ssl.SSLCertVerificationError):
                raise
            raise Failed(
                "This Python can't verify swint's certificate, so nothing was sent. On macOS, Python from python.org "
                "needs `Install Certificates.command` (in its folder under Applications) run once. If a proxy reads "
                "HTTPS, or the server has a private CA, pass that CA with --ca."
            ) from None
    raise Failed("swint accepted none of three codes. Try again later.")


def wait(url, a, until, ca, pause=time.sleep):
    """Until the person has clicked. `pause` passes the time between two looks."""
    while time.monotonic() < until:
        pause(EVERY)
        try:
            r = call(url, "/v1/connect/wait", {}, a.key, ca)
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                continue
            raise Failed(f"swint answered HTTP {e.code}") from None
        except (OSError, ValueError):  # the network is away for a moment
            continue
        if not isinstance(r, dict):  # nor is this an answer
            continue
        if r.get("state") == "connected":
            return r
        if r.get("state") == "cancelled":
            raise Failed("Cancelled. Nothing was connected.")
        if r.get("state") == "gone":
            break
    raise Expired("This link has expired. Nothing was connected.\nRun swint to get a new one.")


def show(link, code, minutes, say):
    """The link, alone on its line so that it can be selected and clicked also where it wraps."""
    say(f"\nConnect this machine to swint\n\nOpen this link in your browser to sign in:\n\n{link}\n")


def listen(link, code, minutes, keys, say):
    """What passes the time while the person is on the page: they can open the link where a browser is in front of
    them, and copy it."""
    can_open = at_a_screen()

    def pause(seconds):
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            pressed = keys.read(left)
            if "c" in pressed.lower():
                say(terminal.copy(link))
            elif can_open and ("\n" in pressed or "\r" in pressed):
                say("Opening it in your browser." if browse(link) else "No browser opened. Copy the link instead.")

    if keys:
        say("Press Enter to open it, or c to copy it.\n" if can_open else "Press c to copy it.\n")
    say(f"Check that the page shows {code}\nWaiting… the link works for {minutes} minutes.")
    return pause


def end(url, key, ca):
    """Ends a machine's key. If that fails, it can still be removed in the console."""
    try:
        call(url, "/v1/machine/end", {}, key, ca)
    except (OSError, ValueError):
        pass


def saved():
    try:
        return json.loads(client.CONFIG.read_text())
    except (OSError, ValueError):
        return {}


def connect(url, console, ca=None, runs=(), say=print):
    """Asks swint, shows the link, waits for the click, and saves the key. One link for each try: once it has run out,
    the person starts again. The login that was there before stays until the new one is confirmed, and a machine that
    was disconnected comes back with the key that it had."""
    had = saved()
    old = (had.get("key") or had.get("was")) if had.get("url") == url else None
    a, until = ask(url, old, runs, ca)
    link, minutes = a.link(console), round((until - time.monotonic()) / 60)
    show(link, a.code, minutes, say)
    with terminal.keys() as keys:
        answer = wait(url, a, until, ca, listen(link, a.code, minutes, keys, say))
    try:
        d = a.check(answer)
        a.agree(d, answer.get("by"))
    except Failed:
        end(url, a.key, ca)
        raise
    client.CONFIG.parent.mkdir(parents=True, exist_ok=True)
    _write(client.CONFIG, {"url": url, "key": a.key, "ca": ca, "account": d["account"], "project": d["project"]})
    if d["pins"]:
        control.pin(d["project"], d["pins"])
    if old and old.startswith("swint_m") and had.get("project") != d["project"]:
        end(url, old, ca)  # it went to another workspace. In the same one, the click has replaced it
    say(f"Connected as {shown(d['account'], 200)}\n")
    return had, d
