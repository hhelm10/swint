"""The key service: the only place that can open a stored key (docs/stored-keys.md). It has no public address.
Only the API calls it, with a token, and the API is not trusted either: what a person wants has to be signed by the
console, and a key leaves only sealed for a machine that was enrolled here.

No request returns a key, and none is ever written to the log."""

import base64
import hashlib
import hmac
import json
import os
import threading
import time

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from swint import keys as providers
from swint import sealed
from swint.commands import STORED, Rejected, _args_ok, check_time, open_envelope, stored_ok, trusted_keys

from .store import No, Store, secrets_of

PROVIDERS = ("openrouter",)  # whose keys can be stored so far
LIFE = 10 * 60 * 1000  # ms a command for this service, or a launch, may live
LATE = 60 * 1000  # ms that a runner may ask after its launch has run out
MAX_BODY = 2 * 1024 * 1024
STALE = 600  # seconds after which the provider is asked again for a key's limit and use


class Service:
    def __init__(self, env, now=time.time, log=lambda line: print(line, flush=True)):
        self.now, self._log, self.asking = now, log, threading.Lock()
        self.token, self.pins, self.people = (
            env["SWINT_KEYS_TOKEN"],
            [p for p in env["SWINT_KEYS_PINS"].replace(",", " ").split()],
            {p.lower() for p in env["SWINT_KEYS_PEOPLE"].replace(",", " ").split()},
        )
        if len(self.token) < 32 or not self.people:
            raise SystemExit("SWINT_KEYS_TOKEN needs 32 characters or more, and SWINT_KEYS_PEOPLE at least one person")
        trusted_keys(self.pins, [])  # raises for a pin that is none
        self.secret, self.old = secrets_of(env)
        self.store = Store(env.get("SWINT_KEYS_FOLDER", "/data"), self.secret, self.old)
        self.log(
            "started",
            secret=self.secret.id,
            pin=sealed.PIN + sealed.sha(self.secret.public),
            **({"wrapped_anew": self.store.moved, "lost": self.store.lost} if self.old else {}),
        )

    def log(self, did, **about):
        self._log(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now())), "did": did, **about}))

    def signed(self, d, late=0):
        """The command in d["command"], if a console that this service trusts has signed it and it has not run out."""
        try:
            c = open_envelope(d.get("command"), trusted_keys(self.pins, [d.get("control_key")]))
            check_time({**c, "expires": c["expires"] + late}, int(self.now() * 1000))
        except Rejected as e:
            raise No(f"not accepted by the key service: {e.reason}") from None
        if c["expires"] - c["issued"] > LIFE:
            raise No("not accepted by the key service: it lives too long")
        return c

    # ---- for the console

    def list(self, d):
        if not isinstance(d.get("project"), str):
            raise No("which project?")
        out = self.store.listed(d["project"], self.now())
        if any(self.now() - k["asked"] > STALE for k in out["keys"]) and self.asking.acquire(blocking=False):
            threading.Thread(target=self.ask_again, args=(d["project"],), daemon=True).start()
        return {
            "public": sealed.text_of(self.secret.public, sealed.SERVICE),
            "providers": list(PROVIDERS),
            **{k: [{a: b for a, b in x.items() if a != "asked"} for x in v] for k, v in out.items()},
        }

    def ask_again(self, project):
        """A key's limit and use, as its provider tells them now. Nobody waits for this."""
        try:
            for k in self.store.listed(project, self.now())["keys"]:
                if self.now() - k["asked"] <= STALE or not k["readable"]:
                    continue
                with self.store.open() as c:
                    r = c.execute("select * from keys where id = ?", (k["id"],)).fetchone()
                if not r:
                    continue
                try:
                    about = {**providers.ask(r["provider"], self.store.unlock(r)), "works": True}
                except ValueError:
                    about = {"works": False}
                except providers.Unknown:
                    about = json.loads(r["about"])
                with self.store.open() as c:
                    c.execute(
                        "update keys set about = ?, asked = ? where id = ? and kept = ?",
                        (json.dumps(about), self.now(), r["id"], r["kept"]),
                    )
        except (No, OSError) as e:
            self.log("could not ask a provider", why=type(e).__name__)
        finally:
            self.asking.release()

    def change(self, d):
        """Adds, replaces, changes or removes a key, as a person signed it."""
        c = self.signed(d)
        a = c["args"]
        if c["op"] != STORED or not stored_ok(a):
            raise No("not accepted by the key service: malformed")
        if c["by"].lower() not in self.people:
            raise No("stored keys are not open to this account yet")
        project, id, now = c["project"], a["id"], self.now()
        key = None
        if "sealed_sha256" in a:
            with self.store.open() as db:
                provider = a["provider"] if a["do"] == "add" else self.store.one(db, project, id)["provider"]
            if provider not in PROVIDERS:
                raise No(f"keys of {provider} cannot be stored yet")
            key = self.opened(d.get("sealed"), a["sealed_sha256"], project, id, provider)
            try:
                about = {**providers.ask(provider, key), "works": True}
            except (ValueError, providers.Unknown) as e:  # neither has any of the key in it
                raise No(f"{str(e).rstrip('.')}. Nothing was saved") from None
        with self.store.open() as db:
            self.store.once(db, c, now)
            if a["do"] == "add":
                if db.execute("select 1 from keys where id = ?", (id,)).fetchone():
                    raise No("this was already done")
                self.store.alone(db, project, provider, a["runners"])
                wrapped, kept = self.store.lock(project, provider, id, key)
                db.execute(
                    """insert into keys (id, project, provider, label, tail, runners, usd, added, added_by, about,
                        asked, secret, wrapped, kept) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        id,
                        project,
                        provider,
                        a["label"].strip(),
                        key[-4:],
                        json.dumps(a["runners"]),
                        a["usd"],
                        now,
                        c["by"],
                        json.dumps(about),
                        now,
                        self.secret.id,
                        wrapped,
                        kept,
                    ),
                )
            else:
                r = self.store.one(db, project, id)
            if a["do"] == "replace":
                wrapped, kept = self.store.lock(project, provider, id, key)
                db.execute(
                    """update keys set tail = ?, added = ?, added_by = ?, used = null, about = ?, asked = ?,
                        secret = ?, wrapped = ?, kept = ? where id = ?""",
                    (key[-4:], now, c["by"], json.dumps(about), now, self.secret.id, wrapped, kept, id),
                )
            if a["do"] == "rules":
                self.store.alone(db, project, r["provider"], a["runners"], id)
                db.execute(
                    "update keys set runners = ?, usd = ? where id = ?", (json.dumps(a["runners"]), a["usd"], id)
                )
            if a["do"] == "remove":
                db.execute("delete from keys where id = ?", (id,))
        self.log(
            a["do"],
            key=id,
            project=project,
            by=c["by"],
            command=c["id"],
            **{k: a[k] for k in ("provider", "runners", "usd") if k in a},
        )
        return {"id": id}

    def opened(self, blob, sha256, project, id, provider):
        """The key as the person typed it, sealed in their browser."""
        try:
            raw = base64.b64decode(blob, validate=True) if isinstance(blob, str) and len(blob) < 8000 else b""
        except ValueError:
            raw = b""
        if hashlib.sha256(raw).hexdigest() != sha256:
            raise No("not accepted by the key service: this is not what was signed")
        for s in filter(None, (self.secret, self.old)):
            try:
                key = sealed.unseal(s.seed, sealed.for_service(project, id, provider), raw).decode("ascii")
            except ValueError:
                continue
            try:
                providers.shaped(provider, key)
            except ValueError as e:
                raise No(str(e)) from None
            return key
        raise No("not accepted by the key service: it was sealed for another one. Reload the page and try again")

    # ---- for a runner

    def deliver(self, d):
        """A key for one live run, sealed for the machine that the launch names. The launch is checked here again,
        as its machine does."""
        c = self.signed(d, LATE)
        a, provider, project, run, now = c["args"], d.get("provider"), c["project"], c["run"], self.now()
        if c["op"] != "launch" or not _args_ok("launch", a) or a["mode"] != "live" or run == "*":
            raise No("a stored key is only for a live run")
        try:
            public = sealed.parse(d.get("runner_key"), sealed.RUNNER)
        except ValueError:
            raise No("that machine has not said what to seal a key for") from None
        if "design_sha256" in a:
            text = d.get("design")
            if (
                not isinstance(text, str)
                or hashlib.sha256(text.encode("utf-8", "replace")).hexdigest() != a["design_sha256"]
            ):
                raise No("the design is not the one that was signed")
            if provider not in {m.get("provider") for m in models_in(json.loads(text))}:
                raise No(f"that run calls no model of {provider}")
        with self.store.open() as db:
            m = db.execute(
                "select sha256 from runners where project = ? and name = ?", (project, a["runner"])
            ).fetchone()
            if not m or not hmac.compare_digest(m["sha256"], sealed.sha(public)):
                raise No(
                    f"{a['runner']} is not enrolled for stored keys" + (" with the key that it has now" if m else "")
                )
            r = next(
                (
                    r
                    for r in db.execute("select * from keys where project = ? and provider = ?", (project, provider))
                    if a["runner"] in json.loads(r["runners"])
                ),
                None,
            )
            if not r:
                raise No(f"no stored key of {provider} is for {a['runner']}")
            if db.execute(
                "select 1 from runs where project = ? and run = ? and provider = ?", (project, run, provider)
            ).fetchone():
                raise No("that run was already given its key")
            left = None if r["usd"] is None else r["usd"] - self.store.spent(db, r["id"], now)
            if left is not None and left < 0.0001:
                raise No(f"the limit of the stored key {r['label']}, ${r['usd']:g} a month, is used up")
            usd = a["usd"] if left is None else min(a["usd"], round(left, 6))
            key = self.store.unlock(r)
            db.execute(
                "insert into runs (project, run, provider, key, at, held) values (?, ?, ?, ?, ?, ?)",
                (project, run, provider, r["id"], now, usd),
            )
            db.execute("update keys set used = ? where id = ?", (now, r["id"]))
        blob = sealed.seal(
            public,
            sealed.for_run(project, run, a["runner"], provider, r["id"]),
            json.dumps({"key": key, "receipt": self.secret.receipt(project, run, r["id"]), "usd": usd}).encode(),
        )
        self.log("deliver", key=r["id"], project=project, run=run, runner=a["runner"], usd=usd, launched_by=c["by"])
        return {"id": r["id"], "label": r["label"], "sealed": base64.b64encode(blob).decode()}

    def spent(self, d):
        """What a run has cost, from the runner that had the key. Without it, the run counts at its full cap."""
        project, run, id, usd = (d.get(k) for k in ("project", "run", "key", "usd"))
        if not all(isinstance(x, str) and len(x) < 200 for x in (project, run, id, usd, d.get("mac"))):
            raise No("malformed")
        mac = [sealed.receipt(s.receipt(project, run, id), run, id, usd) for s in filter(None, (self.secret, self.old))]
        try:
            amount = float(usd)
        except ValueError:
            amount = -1
        if not any(hmac.compare_digest(m.encode(), d["mac"].encode()) for m in mac) or not 0 <= amount < 1e9:
            raise No("that did not come from the runner of that run")
        with self.store.open() as db:
            new = db.execute(
                "update runs set spent = ? where project = ? and run = ? and key = ? and spent is null",
                (amount, project, run, id),
            ).rowcount
        if new:
            self.log("spent", key=id, project=project, run=run, usd=amount)
        return {"ok": True}


def models_in(x):
    """Every choice of a model in a design, wherever it stands."""
    if isinstance(x, dict):
        if isinstance(x.get("connection"), str) and isinstance(x.get("provider"), str):
            yield x
        for v in x.values():
            yield from models_in(v)
    elif isinstance(x, list):
        for v in x:
            yield from models_in(v)


def app(env=None, **kw):
    s = Service(os.environ if env is None else env, **kw)

    def route(do):
        async def handle(request):
            if not hmac.compare_digest(request.headers.get("authorization", "").encode(), f"Bearer {s.token}".encode()):
                return JSONResponse({"detail": "not for you"}, 401)
            size = request.headers.get("content-length", "")
            if not (size.isascii() and size.isdigit() and int(size) <= MAX_BODY):
                return JSONResponse({"detail": "too long"}, 413)
            try:
                d = json.loads(await request.body())
                return JSONResponse(await run_in_threadpool(do, d if isinstance(d, dict) else {}))
            except No as e:
                return JSONResponse({"detail": str(e)}, 409)
            except (ValueError, RecursionError):
                return JSONResponse({"detail": "malformed"}, 422)

        return handle

    async def healthz(_):
        return JSONResponse({"ok": True})

    a = Starlette(
        routes=[
            Route("/healthz", healthz),
            *(Route(f"/{n}", route(getattr(s, n)), methods=["POST"]) for n in ("list", "change", "deliver", "spent")),
        ]
    )
    a.state.service = s
    return a
