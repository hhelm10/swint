"""How a console signs what it sends to agents: PROTOCOL.md and docs/crypto.md. What checks it is in
commands.py.

swint's own console uses this file as it stands. The client never signs commands; the seeds are all that is secret about
it."""

import base64
import hashlib
import json
import secrets
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey

PREFIX = b"swint-command-v2\n"
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def b64(b):
    return base64.b64encode(b).decode()


def ulid(ms):
    n = ms << 80 | secrets.randbits(80)
    return "".join(ALPHABET[n >> s & 31] for s in range(125, -1, -5))


def raw_seed(seed):
    """The 64 random bytes of a seed, 32 for each algorithm. What is wrong with one is never said with the seed in
    it."""
    try:
        raw = base64.b64decode(seed.strip(), validate=True)
    except ValueError:
        raw = b""
    if len(raw) != 64:
        raise ValueError("a seed must be base64 of 64 bytes")
    return raw


class ControlKey:
    def __init__(self, seed):
        raw = raw_seed(seed)
        self._ed, self._ml = Ed25519PrivateKey.from_private_bytes(raw[:32]), MLDSA65PrivateKey.from_seed_bytes(raw[32:])
        public = self._ed.public_key().public_bytes_raw() + self._ml.public_key().public_bytes_raw()
        digest = hashlib.sha256(public).hexdigest()
        self.id, self.pin = digest[:16], "swint-control-v2:" + digest
        self.public = "swint-control-v2-public:" + b64(public)

    def sign(self, project, run, op, args, by, reason="", life=3600, now=None):
        """An envelope for POST /v1/commands, good for `life` seconds from `now`, in ms. Callers check first who is
        asking."""
        now = now or int(time.time() * 1000)
        payload = json.dumps(
            {
                "id": ulid(now),
                "project": project,
                "run": run,
                "op": op,
                "args": args,
                "by": by,
                "reason": reason,
                "issued": now,
                "expires": now + life * 1000,
            }
        ).encode()
        m = PREFIX + payload
        return {
            "v": 2,
            "key": self.id,
            "payload": b64(payload),
            "sigs": {"ed25519": b64(self._ed.sign(m)), "ml-dsa-65": b64(self._ml.sign(m))},
        }
