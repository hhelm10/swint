"""What is signed in two ways, Ed25519 and ML-DSA-65: commands of an operator, and messages of agents that are
connected (docs/crypto.md)."""

import base64
import hashlib
from typing import Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

MAX_MESSAGE = 50_000  # characters that a person or an agent may write at once
PAGE = 2 * 1024 * 1024  # of signed text in one answer, where a watch or a runner asks for what is new
PUBLIC = "swint-control-v2-public:"  # then both public keys, Ed25519 first, in base64


class Signatures(BaseModel):
    """Both are required."""

    model_config = ConfigDict(extra="forbid")
    ed25519: str = Field(max_length=100)
    mldsa65: str = Field(alias="ml-dsa-65", max_length=5000)


class Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    v: Literal[2]
    key: str = Field(pattern=r"^[0-9a-f]{16}$")
    payload: str = Field(max_length=880_000)  # 640 KB in base64: the longest message, however its JSON is written
    sigs: Signatures


def too_long(text):
    """Why, if a text has more characters than a message may have."""
    return (
        f"{len(text):,} characters, and a message has at most {MAX_MESSAGE:,}"
        if isinstance(text, str) and len(text) > MAX_MESSAGE
        else None
    )


def page(query, args, most=100):
    """`query` selects rows with seq and payload. (SQL, its parameters) for the first of them that are not too much for
    one answer, and for one at least."""
    return (
        f"""select * from (select *, sum(octet_length(payload)) over (order by seq) - octet_length(payload) as before
               from ({query} order by seq limit {most}) q) q
               where before < {PAGE} order by seq""",
        args,
    )


def parse_key(text):
    """ "swint-control-v2-public:<base64>" -> (key id, 1,984 bytes: Ed25519, then ML-DSA-65)."""
    text = text.strip()
    try:
        raw = base64.b64decode(text[len(PUBLIC) :], validate=True) if text.startswith(PUBLIC) else b""
    except ValueError:
        raw = b""
    if len(raw) != 32 + 1952:
        raise ValueError(f"a public control key looks like {PUBLIC}<base64>")
    return key_id(raw), raw


def key_id(public):
    return hashlib.sha256(public).hexdigest()[:16]


def check(public, message, ed25519, mldsa65):
    """Raises InvalidSignature unless both signatures are right."""
    Ed25519PublicKey.from_public_bytes(public[:32]).verify(ed25519, message)
    MLDSA65PublicKey.from_public_bytes(public[32:]).verify(mldsa65, message)


def raw(e):
    """(the bytes that were signed, both signatures)"""
    try:
        payload, *sigs = (base64.b64decode(t, validate=True) for t in (e.payload, e.sigs.ed25519, e.sigs.mldsa65))
    except ValueError:
        raise HTTPException(422, "payload and sigs must be base64") from None
    return payload, sigs
