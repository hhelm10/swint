"""The console's half of a command, checked by the half that runs on the agents' machines."""

import base64

import pytest

pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")
from swint import commands, signing  # noqa: E402

SEED = base64.b64encode(b"\x01" * 32 + b"\x02" * 32).decode()


def test_what_it_signs_is_taken():
    k = signing.ControlKey(SEED)
    assert commands.pin_of(commands.parse_public(k.public)) == k.pin
    keys = commands.trusted_keys([k.pin], [k.public])
    c = commands.open_envelope(k.sign("p", "r1", "message", {"text": "héllo"}, "op@example.com"), keys)
    assert (c["project"], c["run"], c["op"], c["args"]) == ("p", "r1", "message", {"text": "héllo"})
    with pytest.raises(commands.Rejected):
        commands.open_envelope(
            signing.ControlKey(base64.b64encode(bytes(64)).decode()).sign("p", "r1", "stop", {}, "x"), keys
        )


def test_a_seed_has_64_bytes():
    for bad in ("x", "AAAA", SEED[:-4]):
        with pytest.raises(ValueError) as e:
            signing.ControlKey(bad)
        assert str(e.value) == "a seed must be base64 of 64 bytes"
