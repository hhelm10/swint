"""What a person sees of connecting this machine: the link that the first `swint` shows, and `swint login`. login.py does
the work."""

import json
import os
import ssl
import sys
from pathlib import Path

from . import login, runner_config
from .client import CONFIG, SPOOL, Transport, check_url, opener, settings
from .harnesses import HARNESSES
from .offsets import Offsets


def transport():
    url, key, ca = settings()
    if not url or not key:
        sys.exit("This machine isn't connected to swint yet. Run `swint` in a terminal.")
    return Transport(url, key, ca=ca, tell=lambda line: print(line, file=sys.stderr))


def sent_before(offsets):
    """The runs that this machine has sent something of, for the login that makes them its own. Where it noted nothing,
    all of its sessions: swint gives the new key only runs of the old key's workspace that no machine has yet."""
    ids = []
    for h in HARNESSES.values():
        try:
            ids += [(str(p) in offsets, h.RUN + h.session_of(p)) for p in h.sessions()]
        except (OSError, ValueError):
            continue
    sent = [i for seen, i in ids if seen]
    return (sent or [i for _, i in ids])[:1000]


def yes(question, default):
    try:
        said = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    except EOFError:
        return False
    return default if not said else said in ("y", "yes")


def connect_here(url=None, console=None, ca=None, ask=True):
    """Connects this machine. `swint login` asks first where it is connected already; the first `swint` just shows the
    link, which connects nothing by itself."""
    had, ca = login.saved(), ca or settings()[2]  # the CA that this machine trusts already
    url, offsets = check_url(url or os.environ.get("SWINT_URL") or had.get("url") or login.URL), Offsets()
    console = check_url(console) if console else login.console_of(url)
    if ask and had.get("key"):
        ok = yes(
            "This machine is connected "
            f"already{', as ' + login.shown(had['account'], 200) if had.get('account') else ''}. Connect it again?",
            False,
        )
        if not ok:
            raise login.Failed("Not connected. Nothing was sent.")
    had, now = login.connect(url, console, ca, sent_before(offsets.d))
    # what the old workspace has, the new one may not: send sessions from their beginning
    if had.get("project") != now["project"]:
        Offsets.forget()
        if any(SPOOL.glob("*.json")):
            print(
                f"Some batches couldn't be sent earlier; they are in {SPOOL}. They were meant for the earlier "
                f"connection: `swint flush --anywhere` would send them to {login.shown(now['account'], 200)}."
            )


def first_login(again=False):
    """A watch on a machine that isn't connected, or whose key no longer works: the link first, if somebody is there to
    open it."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("This machine isn't connected to swint yet. Run `swint` in a terminal.")
    try:
        connect_here(ask=False)
    except (login.Failed, ValueError, OSError) as e:
        sys.exit(f"{e}")
    except KeyboardInterrupt:
        sys.exit("\nNothing was connected.")


def cmd_login(a):
    if sys.stdin.isatty() and not a.runner:
        try:
            return connect_here(a.url, a.console, Path(a.ca).read_text() if a.ca else None)
        except (login.Failed, ValueError, OSError) as e:
            sys.exit(f"{e}")
        except KeyboardInterrupt:
            sys.exit("\nNothing was connected.")
    ca = Path(a.ca).read_text() if a.ca else None
    try:
        url = check_url(a.url or login.URL)
        opener(ca)
    except (ValueError, ssl.SSLError) as e:
        sys.exit(str(e) if isinstance(e, ValueError) else f"Not a usable CA certificate: {a.ca}")
    key = sys.stdin.readline().strip()
    if not key.startswith("swint_"):
        sys.exit("Expected a key starting with swint_ on standard input.")
    path = runner_config.LOGIN if a.runner else CONFIG
    path.parent.mkdir(parents=True, exist_ok=True)
    old = os.umask(0o077)
    try:
        path.write_text(json.dumps({"url": url, "key": key, "ca": ca}))
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    print(f"Saved {path} (key prefix {key.split('_')[1]}).")
