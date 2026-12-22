"""What the person at this machine wrote into runner.json, and what it allows: templates, designs, models, limits,
folders (docs/runner.md).

Every file it names is checked: only this user, or root, may be able to change it."""

import hashlib
import json
import os
import re
import shlex
import stat
import sys
from pathlib import Path

from . import gateway, schema, sealed, swarm, template
from .client import CONFIG
from .commands import trusted_keys

PROTOCOL = 1
STORABLE = ("openrouter",)  # whose keys swint can store so far
SETUP, LOGIN = CONFIG.with_name("runner.json"), CONFIG.with_name("runner-login.json")
KEYS = CONFIG.with_name("keys.env")  # where `swint key` puts the model keys, unless runner.json names another file
FOLDER = Path(os.environ.get("SWINT_STATE", Path.home() / ".local" / "state" / "swint")) / "runner"
CONNECTION, MAX_DESIGN = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*"), 512 * 1024
DESIGN = json.loads(Path(__file__).with_name("swarm.schema.json").read_text())
VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# models that cost more for long prompts, as their makers' price pages said on 2026-12-19
LONG = (
    (re.compile(r"anthropic:claude-haiku-5-5"), 100_000),
    (re.compile(r"openai:gpt-(6|5\.[456])(?!.*-(mini|nano))"), 272_000),
    (re.compile(r"google:gemini-3\.1-pro"), 200_000),
)


def _need(ok, why):
    if not ok:
        raise ValueError(why)


def _steps(path):
    """Everything that decides what this path leads to: each folder from / down, each symlink, and what those lead
    to."""
    here, left, hops = "/", os.path.abspath(path).split("/")[1:], 0
    yield here, os.lstat(here)
    while left:
        step = left.pop(0)
        if step in ("", "."):
            continue
        if step == "..":
            here = os.path.dirname(here)
            continue
        at = os.path.join(here, step)
        s = os.lstat(at)
        yield at, s
        if not stat.S_ISLNK(s.st_mode):
            here = at
            continue
        hops += 1
        _need(hops <= 40, f"{path} goes through too many symlinks")
        to = os.readlink(at)
        left, here = to.split("/") + left, "/" if to.startswith("/") else here


def _safe(path, what, secret=False):
    """Only this user, or root, may change it or put something else in its place; with `secret`, only this user may read
    it."""
    steps = list(_steps(path))
    for i, (at, s) in enumerate(steps):
        mode, last = s.st_mode, i == len(steps) - 1
        # in a sticky folder, such as /tmp, only its owner can replace an entry, and the owner of each entry is checked
        # here too. It will not do as the folder itself: anyone could add a file for the program to load
        open_ = mode & (stat.S_IWGRP | stat.S_IWOTH) and not stat.S_ISLNK(mode) and (last or not mode & stat.S_ISVTX)
        _need(
            s.st_uid in (os.getuid(), 0) and not open_,
            f"{what} {path}: {at} can be changed by other users (owner {s.st_uid}, mode {stat.S_IMODE(mode):04o})",
        )
    _need(not secret or not steps[-1][1].st_mode & 0o077, f"{what} {path} can be read by other users: chmod 600 it")


def read_env(path):
    """NAME=value lines, as in other env files. Nothing is expanded."""
    out = {}
    for n, line in enumerate(Path(path).read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, eq, value = (line[7:] if line.startswith("export ") else line).partition("=")
        name, value = name.strip(), value.strip()
        # never the line itself: it may be a key
        _need(eq and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name), f"line {n} of {path} is not NAME=value")
        out[name] = value[1:-1] if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'" else value
    return out


def secrets_in(path, what):
    """What an env file for keys holds. One that is not there yet holds none: `swint key add` makes it."""
    if not os.path.lexists(path):
        return {}
    _safe(path, what, secret=True)
    return read_env(path)


class Listed:
    """One template of the config, with what a launch may do with it."""

    def __init__(self, d):
        _need(isinstance(d, dict), "each template must be an object")
        odd = set(d) - {"file", "command", "cwd", "env_file", "live", "max_usd", "max_minutes", "change", "gateway"}
        _need(not odd, f"a template has an unknown setting: {', '.join(sorted(odd))}")
        for k in ("file", "cwd") + (("env_file",) if "env_file" in d else ()):
            _need(isinstance(d.get(k), str) and os.path.isabs(d[k]), f"a template needs {k}, as an absolute path")
        self.file, self.cwd, self.env_file, self.command = d["file"], d["cwd"], d.get("env_file"), d.get("command")
        _need(
            isinstance(self.command, list)
            and self.command
            and all(isinstance(x, str) and "\0" not in x for x in self.command)
            and os.path.isabs(self.command[0]),
            "command must be a list that starts with the absolute path of a program",
        )
        self.live, self.change = d.get("live", False), d.get("change", {})
        self.gateway = d.get("gateway", False)
        _need(
            isinstance(self.live, bool) and isinstance(self.gateway, bool) and isinstance(self.change, dict),
            "live and gateway must be true or false, and change an object",
        )
        for k in ("max_usd", "max_minutes"):
            _need(template.is_number(d.get(k)) and d[k] > 0, f"each template needs {k}, above 0")
        self.max_usd, self.max_minutes = d["max_usd"], d["max_minutes"]
        self.raw = self.check()
        self.t = template.load(self.raw)
        self.id, self.sha256 = self.t["id"], _sha(self.raw)
        for path, rule in self.change.items():
            template.check_rule(self.t["swarm"], path, rule)

    def check(self):
        """Who can change the files, asked again before every start. Returns the template as it is now."""
        _need(os.path.isdir(self.cwd), f"{self.cwd} is not a folder")
        _safe(self.cwd, "the folder")
        _safe(self.file, "the template")
        _need(os.access(self.command[0], os.X_OK), f"{self.command[0]} cannot be run")
        for x in self.command:  # the program, and any script among its arguments
            x = os.path.join(self.cwd, x)
            if os.path.isfile(x):
                _safe(x, "the program")
                _safe(os.path.dirname(os.path.realpath(x)), "the folder")
        if self.env_file:
            _safe(self.env_file, "the env file", secret=True)
            read_env(self.env_file)
        return Path(self.file).read_bytes()

    def env(self):
        return read_env(self.env_file) if self.env_file else {}

    def public(self):
        return {
            "id": self.id,
            "version": self.t["version"],
            "name": self.t["name"],
            "sha256": self.sha256,
            "text": self.raw.decode(),
            "live": self.live,
            "max_usd": self.max_usd,
            "max_minutes": self.max_minutes,
            "change": self.change,
            **({"gateway": True} if self.gateway else {}),
        }


def _prices(models, providers, what, more=False):
    _need(
        isinstance(models, dict) and models,
        f"{what} needs models: for each, such as openrouter:maker/model, the most it may cost per million tokens as "
        "input and output",
    )
    for m, p in models.items():
        _need(
            m.partition(":")[0] in providers and m.partition(":")[2],
            f"{what}: {m[:100]} must be one of {', '.join(providers)}, a colon and the model's id there",
        )
        _need(not m.endswith(":online"), f"{what}: {m[:100]} searches the web, which costs more than its tokens")
        if isinstance(p, dict) and "max_output" in p:  # the longest answer the model can write
            _need(
                schema.KIND["integer"](p["max_output"]) and p["max_output"] >= 1,
                f"{what}: {m[:100]}: max_output must be a whole number of tokens",
            )
            p = {k: v for k, v in p.items() if k != "max_output"}
        if more and isinstance(p, dict):  # "cache_read" and "long" count in the gateway only
            cached, long = p.get("cache_read", 0), p.get("long")
            _need(
                template.is_number(cached) and cached >= 0,
                f"{what}: {m[:100]}: cache_read must be a price per million tokens",
            )
            if long is not None:
                _need(
                    isinstance(long, dict)
                    and {"over", "input", "output"} <= set(long) <= {"over", "input", "output", "cache_read"}
                    and all(template.is_number(x) and x >= 0 for x in long.values())
                    and long["over"] >= 1
                    and all(template.is_number(p.get(k)) and long[k] >= p[k] for k in ("input", "output")),
                    f"{what}: {m[:100]}: long needs over, a number of tokens, and the input and output prices above "
                    "it, no lower than the ordinary ones. It may have cache_read",
                )
            p = {k: v for k, v in p.items() if k not in ("cache_read", "long")}
        _need(
            isinstance(p, dict)
            and set(p) == {"input", "output"}
            and all(template.is_number(x) and x >= 0 for x in p.values())
            and p["input"],
            f"{what}: {m[:100]} needs its highest price per million tokens, as input and output, above 0 (output "
            "may be 0 for embeddings)",
        )


class Models:
    """The model calls that templates may make through the gateway (docs/gateway.md): whose keys, which models,
    at which highest prices."""

    def __init__(self, d):
        _need(
            isinstance(d, dict) and "models" in d and not set(d) - {"env_file", "keys", "models"},
            "gateway needs models, may have env_file and keys, and nothing else",
        )
        self.env_file, self.names, self.models = d.get("env_file", str(KEYS)), d.get("keys", {}), d["models"]
        _need(
            isinstance(self.env_file, str) and os.path.isabs(self.env_file),
            "gateway: env_file must be an absolute path",
        )
        _need(
            isinstance(self.names, dict)
            and all(
                p in gateway.PROVIDERS and isinstance(v, str) and VARIABLE.fullmatch(v) for p, v in self.names.items()
            ),
            f"gateway: keys may give, for a provider ({', '.join(gateway.PROVIDERS)}), the name of another variable "
            "in the env file",
        )
        self.names = {**gateway.KEYS, **self.names}
        _prices(self.models, tuple(self.names), "gateway", more=True)
        self.keys()

    def keys(self):
        """{provider: (provider, its key)}, read again at every start."""
        have = secrets_in(self.env_file, "the env file of the gateway")
        return {p: (p, have[v]) for p, v in self.names.items() if have.get(v)}

    def apart(self, t):
        """A template that uses the gateway must not have its keys as well."""
        mine = {k for _, k in self.keys().values()}
        _need(not mine & set(t.env().values()), f"{t.id}: its env_file holds a key of the gateway. Take it out there")


# starts the swint that is running here, and loads nothing from the folder that the run is in
START = (
    f"import runpy, sys; sys.path[0] = {str(Path(__file__).resolve().parents[1])!r}; "
    "runpy.run_module('swint.swarm', run_name='__main__')"
)


class Designs:
    """What a design from the console may use on this machine (docs/runner.md). swint's own program carries it
    out."""

    id, t = "design", {"version": "1"}

    def __init__(self, d, env_file=None):
        """`env_file`: the gateway's, for a config that names none here."""
        _need(isinstance(d, dict), "designs must be an object")
        odd = set(d) - {"live", "max_usd", "max_minutes", "max_agents", "env_file", "connections", "models"}
        _need(not odd, f"designs has an unknown setting: {', '.join(sorted(odd))}")
        self.live, self.env_file, self.connections, self.models = (
            d.get("live", False),
            d.get("env_file") or env_file or str(KEYS),
            d.get("connections", {p: gateway.KEYS[p] for p in swarm.PROVIDERS}),
            d.get("models"),
        )
        # a variable alone: of the provider that the connection is called after, or else of OpenRouter
        if isinstance(self.connections, dict):
            self.connections = {
                c: v
                if isinstance(v, dict)
                else {"provider": c if c in swarm.PROVIDERS else swarm.PROVIDERS[0], "key": v}
                for c, v in self.connections.items()
            }
        _need(isinstance(self.live, bool), "designs: live must be true or false")
        for k in ("max_usd", "max_minutes"):
            _need(template.is_number(d.get(k)) and d[k] > 0, f"designs needs {k}, above 0")
        self.max_usd, self.max_minutes, self.max_agents = d["max_usd"], d["max_minutes"], d.get("max_agents")
        _need(
            schema.KIND["integer"](self.max_agents) and 1 <= self.max_agents <= 500,
            "designs needs max_agents, from 1 to 500",
        )
        _need(
            isinstance(self.env_file, str) and os.path.isabs(self.env_file),
            "designs: env_file must be an absolute path",
        )
        _need(
            isinstance(self.connections, dict)
            and all(
                CONNECTION.fullmatch(c)
                and set(v) == {"provider", "key"}
                and v["provider"] in swarm.PROVIDERS
                and isinstance(v["key"], str)
                and VARIABLE.fullmatch(v["key"])
                for c, v in self.connections.items()
            ),
            "designs: connections must give, for each connection, the name of a variable in the env file, or its "
            f"provider ({' or '.join(swarm.PROVIDERS)}) and the variable as key",
        )
        _prices(self.models, swarm.PROVIDERS, "designs")
        self.command, self.cwd = [sys.executable, "-c", START], None  # None: it starts in the folder of the run
        self.check()

    def check(self):
        self.keys()

    def env(self):
        """Nothing: the keys stay with the gateway."""
        return {}

    def keys(self):
        """{connection: (provider, its key)}, read again at every start."""
        have = secrets_in(self.env_file, "the env file")
        return {c: (v["provider"], have[v["key"]]) for c, v in self.connections.items() if have.get(v["key"])}

    def public(self):
        """For the console. Neither the names of the variables nor where the file is."""
        return {
            "live": self.live,
            "max_usd": self.max_usd,
            "max_minutes": self.max_minutes,
            "max_agents": self.max_agents,
            "harnesses": ["messages-loop"],
            "sources": [],
            "operator": list(swarm.TAKES),
            "connections": sorted(self.connections),
            "providers": {c: p for c, (p, _) in sorted(self.keys().items())},
            "models": self.models,
            "gateway": True,
            "task": True,
        }

    def start(self):
        return {"connections": {c: v["provider"] for c, v in self.connections.items()}, "models": self.models}

    @staticmethod
    def _pace(d):
        r = d.get("runner")
        return {"dry_turn_seconds": r["dry_turn_seconds"]} if isinstance(r, dict) and "dry_turn_seconds" in r else {}

    def build(self, raw, args, run):
        """The spec of a run from a design. Raises ValueError, in words for the person who launched it, if this machine
        does not allow it."""
        try:
            d = json.loads(raw.decode())
            why = (
                "a design must be an object"
                if not isinstance(d, dict)
                else schema.wrong(DESIGN, {**d, "id": "x", "name": "x", "runner": {"kind": "none", **self._pace(d)}})
            )
        except (ValueError, RecursionError):
            raise ValueError("the design is not JSON") from None
        _need(not why, f"the design is not valid: {why}")
        live, n = args["mode"] == "live", sum(t["n"] for t in d["types"])
        _need(n <= self.max_agents, f"{n} agents, but this machine allows {self.max_agents}")

        def get(name):
            _need(name in d.get("fields", {}), f"a prompt uses {{{{{name[:64]}}}}}, which the design does not define")
            return d["fields"][name]

        spec = {
            **template.fill(d, get),
            "id": re.sub(r"[^a-z0-9]+", "-", run.lower()).strip("-")[:64].strip("-"),
            "name": args["name"],
            "budget": {
                **{k: v for k, v in d.get("budget", {}).items() if k != "usd"},
                **({"usd": args["usd"]} if live else {}),
                "minutes": args["minutes"],
            },
            "runner": {"kind": "one-process", "models": "live"} if live else {"kind": "dry-run", **self._pace(d)},
        }
        why = swarm.cannot(spec, live, self.start()) or next(
            (
                f"the model {a['model']['id']} is not allowed on this machine"
                for a in swarm.agents_of(spec).values()
                if f"{a['model']['provider']}:{a['model']['id']}" not in self.models
            ),
            None,
        )
        _need(not why, why)
        swarm.reach(spec, swarm.agents_of(spec))
        return spec


def _connections(x):
    """Every connection that a spec names for a model, wherever it stands."""
    if isinstance(x, dict):
        if isinstance(x.get("connection"), str) and isinstance(x.get("provider"), str):
            yield x["connection"]
        x = list(x.values())
    for v in x if isinstance(x, list) else ():
        yield from _connections(v)


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def rehearsed(records, sha256):
    """Has this very template file finished a dry run here? It says nothing about the program, which may have changed
    since."""
    return any(
        r["mode"] == "dry-run" and r["state"] == "finished" and r.get("sha256") == sha256 for r in records.values()
    )


def _messages(d):
    """How often the operator may write to the agents of a run."""
    m = {
        "seconds_between": 0,
        "per_run": None,
        **(d.get("operator_messages", {}) if isinstance(d.get("operator_messages", {}), dict) else {"": 0}),
    }
    _need(
        set(m) == {"seconds_between", "per_run"}
        and template.is_number(m["seconds_between"])
        and 0 <= m["seconds_between"] <= 3600
        and (
            m["per_run"] is None
            or isinstance(m["per_run"], int)
            and not isinstance(m["per_run"], bool)
            and 0 <= m["per_run"] <= 10_000
        ),
        "operator_messages takes seconds_between, from 0 to 3600, and per_run, a whole number from 0 to 10000",
    )
    return m


class Setup:
    """The whole of runner.json. Raises ValueError with what is wrong in it."""

    def __init__(self, d, path=None):
        _need(isinstance(d, dict), "the config must be an object")
        odd = set(d) - {
            "name",
            "project",
            "pins",
            "trust_console_launches",
            "max_running",
            "max_usd_per_day",
            "templates",
            "designs",
            "allow_inject",
            "operator_messages",
            "gateway",
            "sandbox",
            "stored_keys",
        }
        _need(not odd, f"unknown setting: {', '.join(sorted(odd))}")
        _need(
            isinstance(d.get("name"), str) and len(d["name"]) <= 64 and template.ID.fullmatch(d["name"]),
            "name must be small letters, digits and dashes",
        )
        _need(
            isinstance(d.get("project"), str) and d["project"],
            "project must be the id of the project, as the console shows it",
        )
        _need(
            isinstance(d.get("pins"), list) and all(isinstance(p, str) for p in d["pins"]),
            "pins must list the control keys to trust",
        )
        trusted_keys(d["pins"], [])  # raises if one does not look like a pin
        self.name, self.project, self.pins = d["name"], d["project"], d["pins"]
        self.trust = d.get("trust_console_launches", False)
        _need(isinstance(self.trust, bool), "trust_console_launches must be true or false")
        _need(
            isinstance(d.get("max_running"), int)
            and not isinstance(d["max_running"], bool)
            and 1 <= d["max_running"] <= 100,
            "max_running must be a whole number from 1",
        )
        _need(
            template.is_number(d.get("max_usd_per_day")) and d["max_usd_per_day"] > 0,
            "max_usd_per_day is required, above 0",
        )
        self.max_running, self.max_usd_per_day = d["max_running"], d["max_usd_per_day"]
        self.inject = d.get("allow_inject", False)
        _need(isinstance(self.inject, bool), "allow_inject must be true or false")
        self.messages = _messages(d)
        # whose keys it takes from swint, for a run, where there is none here (docs/stored-keys.md)
        self.stored = d.get("stored_keys", [])
        _need(
            isinstance(self.stored, list)
            and all(p in STORABLE for p in self.stored)
            and len(set(self.stored)) == len(self.stored),
            f"stored_keys is a list of providers. So far: {', '.join(STORABLE)}",
        )
        self.path, self.gateway = path or SETUP, Models(d["gateway"]) if "gateway" in d else None
        self.designs = Designs(d["designs"], self.gateway and self.gateway.env_file) if "designs" in d else None
        self.templates = self._listed(d.get("templates", []))
        self.sandbox = None
        if "sandbox" in d:
            from . import folders  # Linux only, and the other commands start elsewhere too

            self.sandbox = folders.Folders(d["sandbox"], _steps, self.own)

    def _listed(self, listed):
        """The templates by their ids."""
        _need(
            isinstance(listed, list) and len(listed) <= 50 and (listed or self.designs),
            "list at least one of the templates, or what designs may use",
        )
        out = {}
        for x in listed:
            x = Listed(x)
            _need(x.id not in out, f"two templates have the id {x.id}")
            out[x.id] = x
        for x in out.values():
            _need(not x.gateway or self.gateway, f"{x.id} uses the gateway, but the config has no gateway section")
            if x.gateway:
                self.gateway.apart(x)
        return out

    def own(self):
        """Files and folders of this runner that no agent may see."""
        env = [x.env_file for x in (*self.templates.values(), self.gateway, self.designs) if x and x.env_file]
        return [str(p) for p in (self.path, SETUP, LOGIN, KEYS, FOLDER, FOLDER.parent, *env)]

    def lacks(self, t, spec):
        """The providers whose models a live run of `t` may call, for which there is no key here, and whose stored key
        its owner takes."""
        if not self.stored or not (t is self.designs or t.gateway):
            return []
        have, models = (
            {p for p, _ in (t if t is self.designs else self.gateway).keys().values()},
            (t if t is self.designs else self.gateway).models,
        )
        want = (
            {t.connections[c]["provider"] for c in _connections(spec) if c in t.connections}
            if t is self.designs
            else {m.partition(":")[0] for m in models}
        )
        return sorted(p for p in want if p in self.stored and p not in have)

    def opens(self, t, usd, booked, full, stored=None):
        """The gateway for a live run of `t`, or None if its program calls the models itself. `stored`: keys that swint
        gave for this run. One of this machine goes first."""
        if t is self.designs:
            return gateway.Gateway(
                usd,
                {
                    **{
                        c: (v["provider"], stored[v["provider"]])
                        for c, v in t.connections.items()
                        if v["provider"] in (stored or {})
                    },
                    **t.keys(),
                },
                t.models,
                booked,
                full,
            )
        if not t.gateway:
            return None
        self.gateway.apart(t)
        return gateway.Gateway(
            usd,
            {**{p: (p, k) for p, k in (stored or {}).items()}, **self.gateway.keys()},
            self.gateway.models,
            booked,
            full,
        )

    def needs(self, provider):
        """Who may call this provider's models in live runs, and whether the key for it is there."""
        out, d = {}, self.designs
        if self.gateway and any(m.partition(":")[0] == provider for m in self.gateway.models):
            has = provider in self.gateway.keys()
            out = {t.id: has for t in self.templates.values() if t.live and t.gateway}
        if d and d.live and any(m.partition(":")[0] == provider for m in d.models):
            out["designs"] = any(p == provider for p, _ in d.keys().values())
        return out

    def taking(self, seed):
        """What swint is told of the stored keys that this machine takes."""
        if not seed:
            return {}
        named = self.designs.connections if self.designs else {}
        return {
            "stored_keys": list(self.stored),
            "seal_key": sealed.text_of(sealed.public_of(seed), sealed.RUNNER),
            "stored_connections": {c: v["provider"] for c, v in named.items() if v["provider"] in self.stored},
        }

    def command(self, do, provider):
        return f"swint key {do} {provider}" + (
            "" if Path(self.path) == SETUP else f" --config {shlex.quote(str(self.path))}"
        )

    def live_notes(self, records):
        """What a person should see to before a live launch. The runner cannot check these, or it would start anyway."""
        out, live = [], [t for t in [*self.templates.values(), *([self.designs] if self.designs else [])] if t.live]
        for p in gateway.PROVIDERS:
            who = [w for w, has in self.needs(p).items() if not has]
            if who and p in self.stored:
                out.append(
                    f"there is no key for {p} here, so live runs of {', '.join(who)} need one that is stored in "
                    "swint for this machine"
                )
            elif who:
                out.append(
                    f"no key for {p}, which {' and '.join(who)} may call in live runs. Add it with: "
                    f"{self.command('add', p)}"
                )
        listed = {
            **(self.designs.models if self.designs and self.designs.live else {}),
            **(self.gateway.models if self.gateway else {}),
        }
        short = [m for m, p in listed.items() if p["output"] and "max_output" not in p]
        if short:
            out.append(
                f"no max_output for {', '.join(short)}: where a program sets no limit, an answer may have "
                f"{swarm.ROOM:,} tokens, and a model that can write less may refuse such calls, in a live run only. "
                'Add "max_output" to the prices, from the model\'s page'
            )
        for m, p in (self.gateway.models if self.gateway else {}).items():
            over = next((n for name, n in LONG if name.match(m)), 0)
            if over and "long" not in p:
                out.append(
                    f"{m} costs more for prompts of more than {over:,} tokens, and no price for that is listed, so "
                    f'such calls would be booked too low. Add "long": {{"over": {over}, "input": …, "output": …}} '
                    "to its prices"
                )
        for t in live:
            if t is self.designs or t.gateway:
                pass
            elif not t.env_file:
                out.append(f"{t.id} may run live but has no env_file, so it gets no model key from here")
            elif not any(t.env().values()):
                out.append(f"{t.id} may run live but its env_file is empty")
            done = t is self.designs or rehearsed(records, t.sha256)
            if t is not self.designs:
                has = (
                    "finished a dry run here"
                    if done
                    else "not finished a dry run here yet, so a live launch is refused"
                )
                out.append(f"{t.id}: this template file has {has}")
            if t.max_usd > self.max_usd_per_day:
                out.append(
                    f"{t.id} may spend ${t.max_usd} a run, but only ${self.max_usd_per_day} a day is allowed, so a "
                    "launch at its cap is refused"
                )
        if any(t is not self.designs and not t.gateway for t in live):
            out.append("the spend caps rely on what the template reports, for templates that do not use the gateway")
        if not os.path.isdir("/proc/self"):  # runner_child._marked looks there
            out.append(
                "on this system the runner cannot find a process that a program started in a process group of its own, "
                "or that is left after the runner itself was killed: stop such ones by hand"
            )
        if live:
            out.append(
                "set a limit at the model provider too, on a key used only for this: a program could read any key "
                "that this user can read"
            )
        return out

    def providers(self):
        """Whose models live runs can call, as there is a key here. Names only."""
        return sorted({p for x in (self.gateway, self.designs) if x for p, _ in x.keys().values()})

    def public(self):
        return {
            "name": self.name,
            "providers": self.providers(),
            "protocol": PROTOCOL,
            "trust_console_launches": self.trust,
            "max_running": self.max_running,
            "max_usd_per_day": self.max_usd_per_day,
            "templates": [t.public() for t in self.templates.values()],
            **({"designs": self.designs.public()} if self.designs else {}),
            **({"allow_inject": True, "batches": True} if self.inject else {}),
        }


def load(path=None):
    path = Path(path or SETUP)
    _safe(path, "the config")
    try:
        d = json.loads(path.read_text())
    except ValueError:
        raise ValueError(f"{path} is not valid JSON") from None
    return Setup(d, path)
