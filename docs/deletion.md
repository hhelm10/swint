# Deleting what is no longer used

**Automatic deletion is off until an administrator turns it on.** On themarc.ai it is on, with 14 days.

Where it is on, a session is deleted 14 days after anything last arrived for it, event or heartbeat. An asset is deleted the same way,
as a whole. A watched session sends a heartbeat every 30 seconds, so it stays however quiet it is.

The 14 days are the default. A workspace can set another number, and a swarm's setting wins over it. To keep data for ever, use
`--days never`. Nothing deleted can be brought back from here.

## The rule
- What counts is when something **arrived** (`runs.arrived_at`, by the server's clock), not the time of the last event. An old session that is
  imported today is new today, and an event with a wrong date keeps nothing for ever.
- A launched run that has not ended is never deleted.
- The days come from the swarm (`swarms.keep_days`), or else the workspace (`orgs.keep_days`), or else they are 14. `0` means never.
- Runs that belong together go together or not at all: everything in the swarm of an asset, and otherwise a run with the monitor that watches it.

The view `run_ages` says for each run from when on it may be deleted. The rule stands only there.

## What goes
Events (and with them findings, positions and receipts), agents, edges, commands to the run, its connections with their messages, model
calls of a gateway, the launch with its key, a design that no other launch uses, people's dismissals of its alerts, and a swarm whose last run is gone.

- With a connection, its messages go for the other session too. What its agent read is in its own transcript and stays.
- What a deleted run cost is no longer in any chart or total.
- What stays: the run's id, when it was deleted, and which machine it belonged to (`deleted_runs`), and the entries of the audit log.

`test_every_table_is_accounted_for` fails for a table that nobody has thought about.

## How
`swint_delete_inactive(rows)` does one small step in a transaction of its own: it marks what is due, or deletes some rows of a marked run.
The API calls it once an hour until nothing is due. The function decides what is due, and while the switch is off it only finishes what a person deleted (below), whoever calls it. The
API's own role can delete nothing and can't reach the switch or the days.

Before it marks a run it locks it and looks again, so something that arrives at the last moment keeps it. A marked run is hidden from
every reader at once. If a step is interrupted, the next round goes on with what is marked.

## If the session goes on after all
swint answers a batch for a deleted run with **410**. The client then forgets how far it had sent the session and sends it from its beginning,
with `"again": true` in the first batch. swint takes only such a batch back, and the run belongs to the same machine as before. Another machine gets 404.
A client from before this keeps getting the error, and swint stores nothing of it, so there is never half a session.

The plugin for OpenClaw keeps nothing that it has sent, so an assistant starts anew, and its watch says so.

## Deleting by hand
The person whose workspace it is can delete a session, or a swarm with every session in it, in the console: Delete session on the
session's page and in the ⋯ menu of a swarm's sessions (beside Move and Remove from swarm), and Delete beside Rename on a swarm or an
asset. The console first
says what goes: how many sessions, how many are watched now, and how many agents. A launched run that still runs is stopped first. A swarm with no session in it, as moves can leave one, goes at once.

It reuses all of the above: `swint_delete_runs()` marks the runs at once, with `by_person` and the watch that streamed each one, and
`swint_delete_inactive()` removes them in its small steps, now also while automatic deletion is off. The API wakes it at once rather than
within the hour. The watch that streamed a deleted session hears at its next batch that it is over, and ends; the agent keeps
running. Only a new watch, which the person starts, sends the session again from its beginning. An SDK run or a collector that keeps
sending brings its run back from the beginning, as after automatic deletion.

## For the admin
```
python -m swint_server.admin inactive                                   what would be deleted now, with counts and no content
python -m swint_server.admin keep ORG [--swarm ID] [--days N|never|default]
python -m swint_server.admin deletion on|off|show
```
