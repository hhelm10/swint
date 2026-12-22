"""The agents that `swint watch` can stream, each a module of its own. `swint -t NAME` picks one.

Every module provides all of this, and tests/test_harnesses.py checks it. docs/harnesses.md explains it with
examples.

About the harness
  TITLE         what a person reads, such as "Claude Code"
  RUN           what the id of its runs begins with, before the session's id
  CAPTURES      how much text can be sent, the usual one first
  TAKES         what the console can be allowed to do to a session: of "message", "connect", "pause", "resume", "stop"
  NOTE          a line to show when a watch starts, or None

Which sessions there are. A session is known by its `path`, which need not be its transcript.
  sessions()            the paths, the most recently active first
  place()               the folder where it looks for them
  find(query, paths)    those that fit an id, the start of one or a name; all that tie, so that nobody has to guess
  title(path)           its name, or None. Untrusted text
  session_of(path)      its id, which is also the name of the folder that its watch keeps. Anything but an id of the
                        form that this
                        harness uses is a ValueError
  active(path)          optional: when it last changed, in seconds since 1970, for sessions that are no files. Else the
                        file's time
  short(id)             optional: the id as the list of sessions shows it, where its first 8 characters are the same for
                        many

Reading
  sync(path, transport, capture, role, follow, offsets, swarm, swarm_name)
                        sends it, and goes on while `follow`. With something in TAKES also `seen`, `allows` and
                        `watch_key`, as stream.stream explains them, which does most of this for files with one JSON
                        object a line
  done(path)            called when a watch ends

Writing and control, for a harness with something in TAKES
  add_hooks(session, allow, folder)     puts in place what makes the harness look into the session's folder
  remove_hooks(session, folder)         takes it out again; without a session, for all of them
  given(line)           what a line that `seen` got says the session was told from outside, or None. A message counts as
                        delivered when its text is in there, so nothing that the agent or a tool wrote may be in it
  typed(line)           whether a person wrote a prompt with it. If no hook has answered by then, the hooks don't work

For a harness that runs a hook only once the person trusts it. Only codex.py has this so far.
  HOLDS                 what that person has to do, for the start of the watch. {session} stands for the id
  TODO                  the same, as steps for the list of a watch that starts in the background
  acts(line)            whether the agent runs something with it that the hook must have been asked about

Instead of hooks for messages, where the harness takes them itself. The watch then gives it each message as a whole, and
`given` says the id of the one that a line shows. Only codex.py has this so far.
  push(session, id, text)     hands a message over. Asked again with the same id, it does nothing
  withdraw(session, ids)      takes back those that the session has not been given yet, and returns their ids
  ARRIVES               a sentence for the person who starts the watch: when messages arrive
  rests(line)           True if nothing is taken from this line on until the person writes there again, False if it goes
                        on, else None
"""

from . import antigravity, claude_code, codex, opencode, openclaw

HARNESSES = {
    "claude-code": claude_code,
    "codex": codex,
    "openclaw": openclaw,
    "antigravity": antigravity,
    "opencode": opencode,
}
ALIASES = {"claude": "claude-code", "agy": "antigravity"}


def with_control():
    """Those whose sessions can be given something."""
    return [h for h in HARNESSES.values() if h.TAKES]
