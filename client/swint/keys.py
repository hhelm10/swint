"""`swint key`: the model keys of this machine, which the runner's gateway uses (docs/gateway.md). They stay in
one file that only this user can read, and go nowhere but to their provider. Nothing here prints more of a key than its
last four characters."""

import getpass
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import warnings
from pathlib import Path

from . import gateway, runner_config
from .client import opener
from .template import is_number

SHAPE = re.compile(r"[A-Za-z0-9._-]{20,400}")
# how a key of each provider begins, how one that is not for it does, and a call that costs nothing and shows whether
# the key works
ABOUT = {
    "openrouter": ("sk-or-", (), "/key"),
    "openai": ("sk-", ("sk-or-", "sk-ant-"), "/models"),
    "anthropic": ("sk-ant-", ("sk-ant-admin", "sk-ant-oat"), "/models"),
    # its keys begin in more than one way
    "google": ("", ("sk-",), "/models"),
}
PRICES = {
    "openrouter": '"openrouter:MAKER/MODEL": {"input": 0.3, "output": 1.2}',
    "openai": '"openai:MODEL": {"input": 0.3, "output": 1.2}',
    "anthropic": '"anthropic:MODEL": {"input": 3, "output": 15}',
    "google": '"google:MODEL": {"input": 3, "output": 15}',
}


class Unknown(Exception):
    """The provider could not say whether the key works."""


def tail(key):
    return "…" + key[-4:] if len(key) >= 20 else "…"


def usd(x):
    return f"${x:,.2f}"


def shaped(provider, key):
    """Raises ValueError, without the key in it, if this cannot be a key of the provider."""
    begins, others, _ = ABOUT[provider]
    if not SHAPE.fullmatch(key):
        raise ValueError(
            "That doesn't look like a key. A key has 20 to 400 letters, digits, dots, - and _, without spaces."
        )
    if not key.startswith(begins) or key.startswith(others or ("\0",)):
        raise ValueError(
            f"that is not a key of {provider}"
            + (f": one begins with {begins}" if begins else "")
            + (
                f"{', but' if begins else ': one does'} not {'' if begins else 'begin '}with {' or '.join(others)}"
                if others
                else ""
            )
        )


def ask(provider, key):
    """What the provider says about its key, from a call that costs nothing. ValueError if it does not accept it,
    Unknown if it gave no clear answer."""
    req = urllib.request.Request(
        gateway.PROVIDERS[provider] + ABOUT[provider][2],
        headers={**gateway.headers_for(provider, key), "User-Agent": "swint"},
    )
    try:
        with opener().open(req, timeout=15) as r:
            d = json.loads(r.read(16 * 1024 * 1024))
    except urllib.error.HTTPError as e:
        e.close()
        if e.code == 401 or provider == "google" and e.code == 400:  # Google's answer to a wrong key
            raise ValueError(f"{provider} doesn't accept this key.") from None
        raise Unknown(
            f"{provider} answered HTTP {e.code}"
            + (", which a key with restricted permissions can cause" if e.code == 403 else "")
        ) from None
    except (OSError, ValueError) as e:
        raise Unknown(f"Couldn't reach {provider} ({type(getattr(e, 'reason', None) or e).__name__}).") from None
    d = d.get("data") if isinstance(d, dict) else None
    if provider != "openrouter":
        return {}
    if not isinstance(d, dict):
        raise Unknown(f"{provider}'s answer wasn't understood.")
    if d.get("is_management_key") is True or d.get("is_provisioning_key") is True:
        raise ValueError("That is an openrouter management key, which can't call models. Make an ordinary one.")
    return {
        "limit": d["limit"] if is_number(d.get("limit")) else None,
        "left": d["limit_remaining"] if is_number(d.get("limit_remaining")) else None,
        "reset": d.get("limit_reset") if d.get("limit_reset") in ("daily", "weekly", "monthly") else None,
        "used": d["usage"] if is_number(d.get("usage")) else None,
        "budget": isinstance(d.get("effective_budget"), dict),
    }


def told(provider, d):
    """The limit and the use, in words."""
    if provider != "openrouter":
        return f"{provider} does not tell the limit of a key" + (
            {
                "anthropic": ". Set one for the key's workspace, in the Claude Console",
                "google": ". Set a spend cap for its project, in AI Studio",
            }.get(provider, "")
        )
    used = f", used {usd(d['used'])} so far" if d["used"] is not None else ""
    if d["limit"] is None:
        return ("no limit of its own, but a budget set at openrouter applies" if d["budget"] else "NO LIMIT") + used
    return (
        f"limit {usd(d['limit'])}"
        + (f" {d['reset']}" if d["reset"] else "")
        + (f", {usd(d['left'])} left" if d["left"] is not None else "")
        + used
    )


# ---------- where they are kept


def places(provider, path):
    """[(file, variable)] that live runs read this key from: the gateway's file, and the one of designs if it is
    another."""
    try:
        d = json.loads(Path(path).read_text())
    except FileNotFoundError:
        d = {}
    except ValueError:
        raise ValueError(f"{path} is not valid JSON") from None
    part = lambda x, k: x[k] if isinstance(x, dict) and isinstance(x.get(k), dict) else {}
    g, own = part(d, "gateway"), part(d, "designs")
    out = [(g.get("env_file") or str(runner_config.KEYS), part(g, "keys").get(provider) or gateway.KEYS[provider])]
    if own.get("env_file"):
        name = (
            own.get("connections", gateway.KEYS).get(provider) if isinstance(own.get("connections", {}), dict) else None
        )
        if name and "gateway" not in d:
            out = []  # only designs call models here
        if name and (own["env_file"], name) not in out:
            out.append((own["env_file"], name))
    for file, name in out:
        if not (
            isinstance(file, str)
            and os.path.isabs(file)
            and isinstance(name, str)
            and runner_config.VARIABLE.fullmatch(name)
        ):
            raise ValueError(f"{path}: env_file must be an absolute path, and the names of keys those of variables")
    return out


def kept(file, name):
    """(the key, when `swint key` put it there) or (None, None)."""
    key = runner_config.secrets_in(file, "the env file").get(name) or None
    m = key and re.search(
        rf"(?m)^# swint key {name}: (added \d{{4}}-\d\d-\d\d(?:, not checked)?)$", Path(file).read_text()
    )
    return key, m[1] if m else None


def ready(file):
    """The real path of a file for keys, in a folder that nobody else can change. Raises ValueError if somebody
    could."""
    file = Path(os.path.realpath(file))
    for d in reversed([d for d in file.parents if not d.exists()]):
        d.mkdir(mode=0o700)  # each of them: `parents=True` would give the upper ones the usual mode
    runner_config._safe(
        file if file.exists() else file.parent, "the env file" if file.exists() else "the folder for keys"
    )
    return file


def put(file, name, key=None, checked=True):
    """Set or remove one variable. Every other line stays as it is."""
    file = ready(file)
    old = file.read_text().splitlines() if file.exists() else []
    lines = [x for x in old if not re.match(rf"\s*(export\s+)?{name}\s*=|# swint key {name}: ", x)]
    if key:
        lines += [
            f"# swint key {name}: added {time.strftime('%Y-%m-%d')}" + ("" if checked else ", not checked"),
            f"{name}={key}",
        ]
    tmp = file.with_name(f".{file.name}.{os.getpid()}")
    tmp.unlink(missing_ok=True)
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            f.write("".join(x + "\n" for x in lines))
        os.replace(tmp, file)
    finally:
        tmp.unlink(missing_ok=True)


# ---------- the command


def typed(provider):
    if not sys.stdin.isatty():
        return sys.stdin.readline().strip()
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)  # rather no key than one that shows on the screen
        try:
            return getpass.getpass(f"Key for {provider} (it will not show): ").strip()
        except getpass.GetPassWarning:
            raise ValueError(
                "this terminal cannot hide what you type; pass the key on standard input instead"
            ) from None


def setup_at(path):
    """(the runner's config, or None and why it cannot be read)"""
    try:
        return runner_config.load(path), ""
    except FileNotFoundError:
        return None, f"there is no {path} yet, so nothing runs with this key. docs/runner.md says how to write one"
    except (OSError, ValueError, RuntimeError) as e:
        return None, f"{path} cannot be used yet: {e}"


def add(provider, path, unchecked=False, say=print):
    where = places(provider, path)
    for file, _ in where:
        ready(file)  # before anybody types a key
    setup, why = setup_at(path)
    key = typed(provider)
    shaped(provider, key)
    for t in setup.templates.values() if setup else ():
        if t.gateway and key in t.env().values():  # the runner would refuse to start
            raise ValueError(
                f"the env_file of {t.id} holds this key too, and a template that uses the gateway must not have it. "
                "Take it out there first"
            )
    info = None
    if not unchecked:
        try:
            info = ask(provider, key)
        except Unknown as e:
            if not sys.stdin.isatty():
                raise ValueError(f"{e}, so nothing was saved. --unchecked saves it anyway") from None
            if input(f"{e}. Save the key unchecked? Type yes: ").strip().lower() not in ("y", "yes"):
                raise ValueError("nothing was saved") from None
    had = [kept(f, n)[0] for f, n in where if os.path.lexists(f) and not os.stat(f).st_mode & 0o077]
    for f, n in where:
        put(f, n, key, info is not None)
    old = next((k for k in had if k), None)
    say(
        f"{'replaced the key ' + tail(old) + ' of' if old else 'added a key for'} {provider}: {tail(key)}, "
        + (f"accepted by {provider}; {told(provider, info)}" if info is not None else "NOT checked")
    )
    say(f"kept in {' and '.join(f for f, _ in where)}, which only this user can read")
    if info is not None and provider == "openrouter" and info["limit"] is None and not info["budget"]:
        say(
            "warning: give it a spending limit at openrouter. swint's own cap holds for calls through its gateway, "
            "and any program of this user could read the key"
        )
    if not setup:
        return say(f"note: {why}")
    still = [w for w, has in setup.needs(provider).items() if not has]
    if still:
        say(f"note: {', '.join(still)} still finds no key: {path} names another variable for its connections")
    elif setup.needs(provider):
        say(
            f"live runs of {', '.join(setup.needs(provider))} use it. The runner reads it at the start of each run, "
            "so it needs no restart"
        )
    elif any(
        m.partition(":")[0] == provider
        for m in [*(setup.gateway.models if setup.gateway else ()), *(setup.designs.models if setup.designs else ())]
    ):
        say(f"note: {path} lists models of {provider}, but nothing that uses the gateway may run live yet")
    else:
        say(
            f"note: no model of {provider} is listed yet, so nothing can use it. Add one to `models` in the gateway "
            f"section of {path}, with the most you would pay per million tokens, and restart the runner:\n  "
            f"{PRICES[provider]}"
        )


def show(path, say=print):
    found = False
    for p in gateway.PROVIDERS:
        for file, name in places(p, path):
            key, when = kept(file, name)
            if not key:
                continue
            found = True
            try:
                about = told(p, ask(p, key))
            except (Unknown, ValueError) as e:
                about = str(e)
            say(f"{p:<12}{tail(key):<7}{when or 'added by hand':<19}  {about}\n{'':<12}in {file}")
    if not found:
        say(f"no keys here. Add one with: swint key add {' or '.join(gateway.PROVIDERS)}")


def remove(provider, path, say=print):
    setup, _ = setup_at(path)
    used, gone = list(setup.needs(provider)) if setup else [], []
    for file, name in places(provider, path):
        key = kept(file, name)[0]
        if key:
            put(file, name)
            gone.append(key)
    if not gone:
        raise ValueError(f"there is no key for {provider} here")
    say(
        f"removed the key {tail(gone[0])} of {provider} from this machine. It still works elsewhere: revoke it at "
        f"{provider} too if nobody needs it"
    )
    if used:
        say(
            f"without it, live runs of {', '.join(used)} cannot call models of {provider}. Runs that go on now keep "
            "it until they end"
        )


def main(do, provider, path=None, unchecked=False, rest=()):
    """Raises ValueError with what to tell the person. It never repeats what was typed: that may be a key."""
    path = path or runner_config.SETUP
    if rest:
        raise ValueError(
            "too many arguments. If one was a key, it is in your shell's history now: make a new one. `swint key "
            "add PROVIDER` asks for it"
        )
    if do not in ("add", "list", "remove"):
        raise ValueError("use: swint key add PROVIDER, swint key list, or swint key remove PROVIDER")
    if do == "list":
        if provider:
            raise ValueError("`swint key list` takes no provider")
        return show(path)
    if provider not in gateway.PROVIDERS:
        raise ValueError(f"which provider? One of: {', '.join(gateway.PROVIDERS)}")
    add(provider, path, unchecked) if do == "add" else remove(provider, path)
