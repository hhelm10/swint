"""The swarm schema is in two places: spec/, for people and other programs, and the package, which the runner reads.
They must stay the same, byte for byte. spec/test_spec.py checks it too; this runs with the client's tests."""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_the_two_swarm_schemas_are_the_same():
    if not (ROOT / "spec").is_dir():  # an installed client, without the rest of the repository
        pytest.skip("not in the repository")
    assert (ROOT / "client" / "swint" / "swarm.schema.json").read_bytes() == (
        ROOT / "spec" / "swarm.schema.json"
    ).read_bytes()
