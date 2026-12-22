# The positions worker
Puts the agents of a finished run on the map of its monitor. It reads what they wrote, works out a position per agent
and round on this machine, and adds the positions as events. No text leaves the server, and no model provider is called.

It writes two maps, each with a `space` of its own (see `docs/swarms.md` for the events):

| Space | What a position is |
|---|---|
| `swint.pkps.1` | PKPS, the Product Kernel Perspective Space, in its pooled form: what the agent wrote, minus what other agents wrote when they had been asked similar things |
| `swint.plain.1` | the plain average of what the agent wrote |

- **Text:** the last `output` of an agent in a round. An empty one, one with `cut_off`, and one whose text was not
  stored give no position. Names of agents and numbers are hidden before the model sees the text.
- **What an agent had been asked:** the messages it was last sent before the round. Before the first message this is the
  fixed text "No message yet.", as the worker can't read prompts.
- **Position:** the mean over three rounds, in the three dimensions that hold most of the differences. They have no
  names, as they mean nothing by themselves.
- **Kernel width:** half the median distance between what agents were asked. It was chosen on other data and is not
  tuned to a run.

**How far to trust it.** Each `position-frame` event says how many texts the map rests on (`texts`), how many have no
match, meaning nobody else was asked something close (`without_match`), how far the two maps agree (`agreement`, a rank
correlation of distances), and how much of the differences three dimensions show (`shown`). If most texts have no match,
PKPS is close to the plain map. In our own trials on text, PKPS did not find changes in behavior better than plain
averages did. Neither map shows that agents have stopped working: look at the counts for that.

## Running it
    SWINT_POSITIONS_DSN=postgresql://swint_positions:... python worker.py

- **Every project is off at first.** `python -m swint_server.admin positions ORG PROJECT on` switches one on. The
  database enforces it for reading and for writing: the worker's role, `swint_positions` (migration 015), sees nothing
  of the others.
- In a project that is on, the role can read outputs, messages and positions, add positions, and do nothing else. The
  server sets its password from `SWINT_POSITIONS_PASSWORD` when it starts.
- The log has ids, counts and kinds of errors, never text.
- Runs that sent positions of their own, dry runs and runs without rounds are left alone.
- Each run is worked out in its own process, with at most 15 minutes and 1.5 GB of address space. If that fails, nothing
  is added and the run stays as it was. It is tried again when the worker is started anew.
- The model is all-MiniLM-L6-v2 in 8 bits (Apache 2.0, sentence-transformers), part of the image and checked by hash.

## Tests
    python -m pytest tests

The tests of the worker need a throwaway database with swint's schema (`SWINT_OWNER_DSN`, `SWINT_TEST_SUPERUSER_DSN`)
and the model (`SWINT_MODEL_DIR`). Without them only the sums are tested.
