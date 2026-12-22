"""Sealing for one reader: HPKE (RFC 9180) with X-Wing, which is X25519 and ML-KEM-768 together, HKDF-SHA256 and
AES-256-GCM. The console's page seals a provider's key for the key service, and the service seals it for one runner and
one run (docs/stored-keys.md).

`info` says what the sealed text is for. It opens only with the same one, so a blob cannot be passed off as another."""

import base64
import hashlib
import hmac
import os
from pathlib import Path

from .commands import Unsupported

# then the public key in base64: ML-KEM-768, then X25519
SERVICE, RUNNER = "swint-keys-v1-public:", "swint-runner-v1-public:"
PIN = "swint-keys-v1:"  # then its sha256 in hex
SEED, PUBLIC = 96, 1184 + 32  # bytes


def _hpke():
    try:
        from cryptography.hazmat.primitives import hpke

        return hpke, hpke.Suite(hpke.KEM.MLKEM768_X25519, hpke.KDF.HKDF_SHA256, hpke.AEAD.AES_256_GCM)
    except (ImportError, AttributeError):
        raise Unsupported from None


def _private(seed):
    from cryptography.hazmat.primitives.asymmetric import mlkem, x25519

    if len(seed) != SEED:
        raise ValueError("a private key to open with has 96 bytes")
    return mlkem.MLKEM768PrivateKey.from_seed_bytes(seed[:64]), x25519.X25519PrivateKey.from_private_bytes(seed[64:])


def public_of(seed):
    return b"".join(k.public_key().public_bytes_raw() for k in _private(seed))


def text_of(public, kind):
    return kind + base64.b64encode(public).decode()


def parse(text, kind):
    """The public key in a text of that kind. ValueError if it is none."""
    try:
        raw = (
            base64.b64decode(text[len(kind) :], validate=True)
            if isinstance(text, str) and text.startswith(kind)
            else b""
        )
    except ValueError:
        raw = b""
    if len(raw) != PUBLIC:
        raise ValueError(f"such a public key looks like {kind}<base64>")
    return raw


def sha(public):
    return hashlib.sha256(public).hexdigest()


def seal(public, info, data):
    from cryptography.hazmat.primitives.asymmetric import mlkem, x25519

    hpke, suite = _hpke()
    key = hpke.MLKEM768X25519PublicKey(
        mlkem.MLKEM768PublicKey.from_public_bytes(public[:1184]),
        x25519.X25519PublicKey.from_public_bytes(public[1184:]),
    )
    return suite.encrypt(data, key, info)


def unseal(seed, info, blob):
    """ValueError if it was not sealed for this key and this purpose."""
    from cryptography.exceptions import InvalidTag

    hpke, suite = _hpke()
    try:
        return suite.decrypt(blob, hpke.MLKEM768X25519PrivateKey(*_private(seed)), info)
    except Exception as e:  # what it raises depends on what is wrong, and none of it is for the sender
        if not isinstance(e, (InvalidTag, ValueError)) and type(e).__module__.split(".")[0] != "cryptography":
            raise
        raise ValueError("it was not sealed for this") from None


def for_service(project, id, provider):
    return f"swint-key-v1\n{project}\n{id}\n{provider}".encode()


def for_run(project, run, runner, provider, id):
    return f"swint-key-for-run-v1\n{project}\n{run}\n{runner}\n{provider}\n{id}".encode()


def receipt(secret, run, id, usd):
    """What a runner signs with the secret that came with the key: what its run has cost. `usd` as the text that is
    sent."""
    return hmac.new(
        bytes.fromhex(secret), f"swint-key-spent-v1\n{run}\n{id}\n{usd}".encode(), hashlib.sha256
    ).hexdigest()


def mine(path):
    """This machine's own private key to open with, made at the first call. Only this user can read it."""
    path = Path(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        _hpke()
        seed = os.urandom(SEED)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as f:
            f.write(seed)
        return seed
    with open(fd, "rb") as f:
        if os.fstat(fd).st_mode & 0o077 or os.fstat(fd).st_uid != os.getuid():
            raise ValueError(f"{path} can be read by others: delete it and enrol this machine again")
        seed = f.read(SEED + 1)
    _private(seed)
    return seed
