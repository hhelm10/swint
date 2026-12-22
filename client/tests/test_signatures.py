"""The signature checks against published vectors. They show that the installed library, and how we call it, can be
relied on."""

import gzip
import json
import subprocess
import sys
from pathlib import Path

import pytest

from swint.commands import verify, verify_all

pytest.importorskip("cryptography")
VECTORS = Path(__file__).parent / "vectors"


def cases(text):
    for g in json.loads(text)["testGroups"]:
        pub = g["publicKey"]
        for t in g["tests"]:
            yield bytes.fromhex(pub["pk"] if isinstance(pub, dict) else pub), t


@pytest.mark.parametrize("v", json.loads((VECTORS / "rfc8032_ed25519.json").read_text()), ids=lambda v: v["name"])
def test_rfc_8032(v):
    pub, msg, sig = (bytes.fromhex(v[k]) for k in ("public", "message", "signature"))
    assert verify("ed25519", pub, msg, sig) and not verify("ed25519", pub, msg + b"\0", sig)


@pytest.mark.parametrize(
    "algorithm, text",
    [
        ("ed25519", (VECTORS / "wycheproof_ed25519.json").read_text()),
        ("ml-dsa-65", gzip.decompress((VECTORS / "wycheproof_mldsa65.json.gz").read_bytes())),
    ],
    ids=["ed25519", "ml-dsa-65"],
)
def test_wycheproof(algorithm, text):
    seen, wrong = 0, []
    for pub, t in cases(text):
        seen += 1
        # "acceptable": either answer is right. A context is part of what ML-DSA signs; we never use one
        want = t["result"] == "valid" and not t.get("ctx")
        if (
            t["result"] != "acceptable"
            and verify(algorithm, pub, bytes.fromhex(t["msg"]), bytes.fromhex(t["sig"])) is not want
        ):
            wrong.append((t["tcId"], t["result"], t["comment"], t["flags"]))
    assert seen == 210 and wrong == []


def test_both_are_needed():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey

    a, b = Ed25519PrivateKey.generate(), MLDSA65PrivateKey.generate()
    public = a.public_key().public_bytes_raw() + b.public_key().public_bytes_raw()
    good = {"ed25519": a.sign(b"m"), "ml-dsa-65": b.sign(b"m")}
    assert verify_all(public, b"m", good) is True
    for name in good:
        assert not verify_all(public, b"m", {**good, name: {"ed25519": a, "ml-dsa-65": b}[name].sign(b"other")})
        assert not verify_all(public, b"m", {k: v for k, v in good.items() if k != name})
    assert not verify_all(public, b"m", {}) and not verify_all(public, b"m", {**good, "rsa": b""})
    assert not verify_all(public + b"\0", b"m", good) and not verify_all(public[:-1], b"m", good)


def test_without_the_library_nothing_is_accepted():
    """In a Python that cannot import `cryptography`: the rest of the client loads, and checking a signature is an
    error, not a yes or a no."""
    code = """
import sys
sys.modules["cryptography"] = None
import swint.cli
from swint import commands as c
e = {"v": 2, "key": "k", "payload": "e30=", "sigs": {"ed25519": "A" * 86 + "==", "ml-dsa-65": "A" * 4412}}
try:
    c.open_envelope(e, {"k": bytes(1984)})
except c.Unsupported as x:
    print(x)
print(c.take("nowhere", ["stop"]))
"""
    r = subprocess.run(
        [sys.executable, "-c", code], cwd=Path(__file__).parents[1], capture_output=True, text=True, timeout=60
    )
    assert r.returncode == 0, r.stderr
    assert "cryptography package" in r.stdout and r.stdout.endswith("[]\n")
