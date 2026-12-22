"""Commands of the person who runs the key service, in its own container. Which machines may get keys is decided
only here.

python -m swint_keys enroll PROJECT RUNNER SHA256     the runner prints this line with everything in it
python -m swint_keys withdraw PROJECT RUNNER
python -m swint_keys list
python -m swint_keys pin                              for the console's SWINT_KEYS_PIN"""

import os
import re
import sys
import time

from swint import sealed

from .store import Store, secrets_of


def main(args, env=os.environ, say=print):
    secret, _ = secrets_of(env)
    if args == ["pin"]:
        return say(sealed.PIN + sealed.sha(secret.public))
    store = Store(env.get("SWINT_KEYS_FOLDER", "/data"), secret)
    with store.open() as c:
        if args == ["list"]:
            rows = c.execute("select * from runners order by project, name").fetchall()
            for r in rows:
                say(
                    f"{r['project']}  {r['name']}  {r['sha256']}  "
                    f"since {time.strftime('%Y-%m-%d %H:%M', time.gmtime(r['enrolled']))} UTC"
                )
            return None if rows else say("no machine is enrolled")
        if (
            len(args) == 4
            and args[0] == "enroll"
            and re.fullmatch(r"[0-9a-f-]{36}", args[1])
            and re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", args[2])
            and re.fullmatch(r"[0-9a-f]{64}", args[3])
        ):
            c.execute(
                """insert into runners (project, name, sha256, enrolled) values (?, ?, ?, ?)
                    on conflict (project, name) do update set sha256 = excluded.sha256, enrolled = excluded.enrolled""",
                (*args[1:], time.time()),
            )
            return say(f"{args[2]} can now be given stored keys, where the console allows it for a key")
        if len(args) == 3 and args[0] == "withdraw":
            n = c.execute("delete from runners where project = ? and name = ?", args[1:]).rowcount
            return say(
                f"{args[2]} gets no more keys. A run under way keeps its own until it ends"
                if n
                else "no such machine is enrolled"
            )
    raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
