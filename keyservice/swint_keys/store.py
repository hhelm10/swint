"""The stored keys of providers, encrypted, in one SQLite file on the service's own volume (docs/stored-keys.md).

Each key has a data key of its own, and the service's key wraps that one. Both with AES-256-GCM, bound to project,
provider and id. The service's key is never in this file."""

import contextlib
import hashlib
import hmac
import json
import os
import sqlite3
import time
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from swint import sealed

TABLES = """
create table if not exists keys (id text primary key, project text not null, provider text not null,
    label text not null, tail text not null, runners text not null, usd real,
    added real not null, added_by text not null, used real, about text not null, asked real not null,
        secret text not null, wrapped blob not null, kept blob not null);
create table if not exists runners (project text not null, name text not null, sha256 text not null,
    enrolled real not null, primary key (project, name));
create table if not exists runs (project text not null, run text not null, provider text not null, key text not null,
    at real not null, held real not null, spent real, primary key (project, run, provider));
create table if not exists seen (id text primary key, expires integer not null);
"""


class No(Exception):
    """Why something is refused, in words for the person who asked."""


class Secret:
    """The service's key: 32 random bytes, from which everything else is derived."""

    def __init__(self, text):
        try:
            raw = bytes.fromhex(text.strip())
        except ValueError:
            raw = b""
        if len(raw) != 32:
            raise SystemExit("the service's key must be 64 hex digits")
        derive = lambda what, n: HKDF(algorithm=SHA256(), length=n, salt=None, info=b"swint-keys-v1 " + what).derive(
            raw
        )  # noqa: E731
        self.wrap, self.seed, self.receipts, self.id = (
            AESGCM(derive(b"wrap", 32)),
            derive(b"open", sealed.SEED),
            derive(b"receipts", 32),
            derive(b"id", 8).hex(),
        )
        self.public = sealed.public_of(self.seed)

    def receipt(self, project, run, id):
        """The secret with which a runner reports what that run has cost. Nothing has to be kept for it."""
        return hmac.new(self.receipts, f"{project}\n{run}\n{id}".encode(), hashlib.sha256).hexdigest()


SLOTS = {"A": "SWINT_KEYS_SECRET_A", "B": "SWINT_KEYS_SECRET_B"}


def secrets_of(env):
    """(the service's key, the earlier one or None).

    There are two places for it, and SWINT_KEYS_SECRET_USE says which one counts. Where the service runs, a sealed
    variable can't be read by anybody, so it can't be moved to another name either. For a change, the new key goes into
    the other place."""
    use = env.get("SWINT_KEYS_SECRET_USE", "A").strip()
    if use not in SLOTS:
        raise SystemExit("SWINT_KEYS_SECRET_USE must be A or B")
    now, other = (env.get(SLOTS[x], "").strip() for x in (use, "B" if use == "A" else "A"))
    if not now:
        raise SystemExit(f"{SLOTS[use]} is missing")
    if now == other:
        raise SystemExit("both places have the same key, so nothing would change")
    return Secret(now), Secret(other) if other else None


def bound(project, provider, id, what):
    return f"swint-keys-v1\n{project}\n{provider}\n{id}\n{what}".encode()


class Store:
    def __init__(self, folder, secret, old=None):
        self.file, self.secret = Path(folder) / "keys.db", secret
        with self.open() as c:
            c.executescript(TABLES)
        os.chmod(self.file, 0o600)
        self.moved, self.lost = self.rewrap(old) if old else (0, 0)

    @contextlib.contextmanager
    def open(self):
        """One transaction. What is deleted is overwritten in the file, and no journal with it stays behind."""
        c = sqlite3.connect(self.file, timeout=10, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute("pragma secure_delete = on")
            c.execute("pragma journal_mode = delete")
            c.execute("begin immediate")
            yield c
            if c.in_transaction:
                c.execute("commit")
        finally:
            c.close()  # rolls back what was not committed

    # ---- the cipher

    def lock(self, project, provider, id, key):
        """(the wrapped data key, the encrypted key), each with its nonce in front"""
        data, n1, n2 = AESGCM.generate_key(256), os.urandom(12), os.urandom(12)
        return n1 + self.secret.wrap.encrypt(n1, data, bound(project, provider, id, "data key")), n2 + AESGCM(
            data
        ).encrypt(n2, key.encode(), bound(project, provider, id, "key"))

    def unlock(self, r):
        try:
            data = self.secret.wrap.decrypt(
                r["wrapped"][:12], r["wrapped"][12:], bound(r["project"], r["provider"], r["id"], "data key")
            )
            return (
                AESGCM(data)
                .decrypt(r["kept"][:12], r["kept"][12:], bound(r["project"], r["provider"], r["id"], "key"))
                .decode()
            )
        except InvalidTag:
            raise No(
                "this key cannot be opened any more, as the service has another key of its own now. Replace it"
            ) from None

    def rewrap(self, old):
        """After a change of the service's key: every data key, wrapped anew. The stored keys themselves are
        not touched. (how many, how many could not be opened)"""
        moved = lost = 0
        with self.open() as c:
            for r in c.execute("select * from keys where secret <> ?", (self.secret.id,)).fetchall():
                what, nonce = bound(r["project"], r["provider"], r["id"], "data key"), os.urandom(12)
                try:
                    data = old.wrap.decrypt(r["wrapped"][:12], r["wrapped"][12:], what)
                except InvalidTag:
                    lost += 1
                    continue
                c.execute(
                    "update keys set wrapped = ?, secret = ? where id = ?",
                    (nonce + self.secret.wrap.encrypt(nonce, data, what), self.secret.id, r["id"]),
                )
                moved += 1
        return moved, lost

    # ---- what there is

    @staticmethod
    def spent(c, id, now):
        """Dollars of this month (UTC): a run counts at its full cap until it has said what it cost."""
        month = time.strftime("%Y-%m", time.gmtime(now))
        return sum(
            r["held"] if r["spent"] is None else r["spent"]
            for r in c.execute("select at, held, spent from runs where key = ?", (id,))
            if time.strftime("%Y-%m", time.gmtime(r["at"])) == month
        )

    def listed(self, project, now):
        """Everything that may be shown. Never any part of a key beyond its last four characters."""
        with self.open() as c:
            keys = [
                {
                    **{k: r[k] for k in ("id", "provider", "label", "tail", "usd", "added", "added_by", "used")},
                    "runners": json.loads(r["runners"]),
                    "about": json.loads(r["about"]),
                    "asked": r["asked"],
                    "spent": round(self.spent(c, r["id"], now), 6),
                    "readable": r["secret"] == self.secret.id,
                }
                for r in c.execute("select * from keys where project = ? order by added, id", (project,))
            ]
            return {
                "keys": keys,
                "runners": [
                    dict(r)
                    for r in c.execute(
                        "select name, sha256, enrolled from runners where project = ? order by name", (project,)
                    )
                ],
            }

    @staticmethod
    def one(c, project, id):
        r = c.execute("select * from keys where id = ? and project = ?", (id, project)).fetchone()
        if not r:
            raise No("there is no such key")
        return r

    @staticmethod
    def alone(c, project, provider, runners, but=None):
        """Which key a run gets must never be a guess."""
        for r in c.execute(
            "select id, label, runners from keys where project = ? and provider = ? and id is not ?",
            (project, provider, but),
        ):
            both = set(runners) & set(json.loads(r["runners"]))
            if both:
                raise No(
                    f"{sorted(both)[0]} already uses the key {r['label']} for {provider}. "
                    "A machine can use one for each provider"
                )

    @staticmethod
    def once(c, command, now):
        """A signed command counts once."""
        c.execute("delete from seen where expires < ?", (int(now * 1000),))
        if not c.execute(
            "insert into seen (id, expires) values (?, ?) on conflict do nothing", (command["id"], command["expires"])
        ).rowcount:
            raise No("this was already done")
