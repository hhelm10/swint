"""How far each session of this machine was sent to swint."""

import json
import os
from pathlib import Path

OFFSETS = Path(os.environ.get("SWINT_OFFSETS", Path.home() / ".cache" / "swint" / "offsets.json"))


class Offsets:
    """How far each transcript was sent. Saved on every change, merged with what other watchers saved.
    Losing an entry is harmless: event ids are deterministic, so resending never duplicates."""

    def __init__(self, fresh=False):
        self.d = {} if fresh else self._load()

    @staticmethod
    def _load():
        try:
            return json.loads(OFFSETS.read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def __contains__(self, k):
        return k in self.d

    def __getitem__(self, k):
        return self.d[k]

    def __setitem__(self, k, v):
        if self.d.get(k) == v:
            return
        self.d[k] = v
        OFFSETS.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = OFFSETS.with_name(f"{OFFSETS.name}.{os.getpid()}")
        # the paths of the sessions are this user's business
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            os.fchmod(f.fileno(), 0o600)  # also if one was left behind with other rights
            f.write(json.dumps({**self._load(), k: v}))
        os.replace(tmp, OFFSETS)

    @staticmethod
    def forget():
        OFFSETS.unlink(missing_ok=True)
