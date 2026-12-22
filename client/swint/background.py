"""A watch in the background: `python -m swint.background RUN`, which `swint` starts with the record that it wrote for the
run (watches.py). It holds the run's lock for as long as it lives, and notes in the record how it goes."""

import sys

from . import watch, watches


def main(run):
    d = watches.read(run)
    if not d:
        sys.exit("no such watch")
    try:
        held = watches.Held(run)
    except (OSError, ValueError) as e:
        watches.note(run, why=str(e))
        sys.exit(str(e))
    try:
        watch.run_job(d, foreground=False)
    except watch.Failed as e:
        watches.note(run, why=str(e))
        sys.exit(str(e))
    except SystemExit as e:  # what ends a command elsewhere, such as a machine that is not connected
        watches.note(run, why=str(e.code) if e.code not in (None, 0) else None)
        raise
    finally:
        held.close()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) == 2 else "")
