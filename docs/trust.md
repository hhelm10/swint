# Where trust ends

For somebody who reviews swint. Each row is a place where one side does not believe the other, with the code that decides and the tests that
try to get past it. [SECURITY.md](../SECURITY.md) says the same for users, with what is known to be missing. How to run the tests:
[development.md](development.md).

## What we assume
- **The API may be taken over.** It can then read what was sent and withhold commands. It can't give an agent one, not even together with somebody
  else who signs in to the console.
- **Everything that an agent, a transcript or another agent says is untrusted.** It may try to look like a person, or like swint.
- **The person's own user account is trusted.** Agents, the watch and the runner run as that user, without a sandbox. A hostile program under
  the same account can read swint's key and files. Nothing here claims to stop that.
- **The console is trusted up to what the person allowed** with `-w` and `-x`, or in the runner's config.

## On the person's machine (`client/swint`)
| What is decided | Code | Tests (`client/tests`) |
|---|---|---|
| **Is this command from the console?** Two signatures over the same bytes, Ed25519 and ML-DSA-65, and both must be right | `commands.py`: `verify_all`, `open_envelope` | `test_signatures.py`, `test_commands.py::test_every_byte_is_covered` |
| **Which console?** The person confirms the fingerprint of its key once. Another key later is refused, not asked about | `control.py`: `trust`; `commands.py`: `trusted_keys` | `test_control.py::test_which_key_to_trust`, `test_commands.py::test_only_pinned_keys_are_used` |
| **Can a command run something?** No: there is a fixed list of operations, and any other is refused | `commands.py`: `Inbox.accept` | `test_commands.py::test_refuses_what_is_not_for_here` |
| **Is it for this session, allowed, new and recent?** | `commands.py`: `Inbox.accept` | `test_commands.py`: `test_refuses_what_is_not_for_here`, `test_replays_survive_a_restart_and_a_taken_command`, `test_late_commands_cannot_undo_newer_ones` |
| **Does the permission end with the watch?** The hooks look at a lock that only a living watch holds | `hook.py`: `allowed`; `control.py`: `Listener._hold` | `test_control.py::test_what_is_allowed_ends_with_the_watch`, `test_hooks_are_for_one_session` |
| **Can a message pass for the person, or for swint?** Our words stand around it, and what others wrote is quoted | `commands.py`: `framed` (Codex), `spoken` (the others) | `test_codex_queue.py::test_no_text_or_name_gets_out_of_its_frame`, `test_mcp.py::test_a_message_never_looks_like_the_users` |
| **May this other agent write here?** Only along a connection that a person made in the console, signed by the key of the watch at the other end | `links.py` | `test_links.py`: `test_what_is_not_believed`, `test_without_permission_or_connection` |
| **What leaves the machine?** Secrets are replaced by their form; reasoning is never sent | `redact.py`, each harness's module | `test_redact.py`, and the tests of each harness |
| **Is this the right server?** HTTPS only, a checked certificate, no redirects | `client.py`: `check_url`, `opener` | `test_tls.py` |
| **Was it the right person who clicked at login?** Both ends prove that they saw the same code and key ([PROTOCOL.md](../PROTOCOL.md), sections 1.6 and 1.7) | `login.py` | `test_login.py`: `test_a_forged_answer_saves_nothing_and_keeps_the_old_login` |

## In the API (`server/swint_server`)
| What is decided | Code | Tests (`server/tests`) |
|---|---|---|
| **Whose data is this?** Postgres itself checks the workspace for every row. The API's role owns no table and can't switch that off, and the API doesn't start with another role | `db.py`: `tenant`, `check_app_role`; the policies in `migrations/` | `test_api.py::test_rls_holds_without_app_filters`, `test_people.py::test_two_people_cannot_reach_each_other`, `test_bootstrap.py::test_api_refuses_privileged_roles` |
| **What may this key do?** Scopes, one project, and for some keys one run | `auth.py` | `test_api.py::test_auth_and_scopes`, `test_runners.py::test_a_run_key_is_for_its_run` |
| **What may a machine's key do?** Send and listen for its own sessions. It reads nothing, except which swarm is meant by one name ([harnesses.md](harnesses.md#what-a-watch-allows)) | `auth.py`: `owns`; `migrations/018_machines.sql`; `swarms.py`: `find` | `test_connect.py::test_a_machine_reaches_only_its_own_runs`, `test_swarms.py::test_a_swarm_by_its_name` |
| **May this machine join this workspace?** A signed-in person clicks, and the code by itself gives nothing. No key or link secret is kept, and none is written to a log or an error | `connect.py`, `migrations/018_machines.sql` | `test_connect.py`: `test_codes_cannot_be_guessed`, `test_the_code_alone_gives_nothing_to_a_terminal`, `test_only_a_person_confirms`, `test_nothing_secret_is_kept_or_said` |
| **Who signed in?** Google's signature, for this console | `google.py`, `people.py` | `test_people.py::test_only_google_s_word_for_this_console_counts` |
| **May this be deleted?** A function in the database decides. The API's role can delete nothing by itself | `migrations/019_delete_inactive.sql` | `test_deletion.py`: `test_switched_off_nobody_deletes`, `test_something_that_arrives_at_the_last_moment_keeps_it` |
| **Can history be changed?** Events, commands and the audit log can only be added to. Each command adds a line to the audit log with who signed it, its operation, run and reason, the console key and the API key | the grants in `migrations/` | `test_api.py::test_events_are_append_only`, `test_commands.py::test_audit_and_append_only` |

Functions marked `security definer` run with the owner's rights, so they are where a mistake would cost most. They are all in `migrations/`:
`grep -n "security definer" server/swint_server/migrations/*.sql`.

## In the console
Its code is not public, so you can't check these here. The tests are `test_who_signs.py` in its repository.

| What is decided | Tests |
|---|---|
| **Whose key signs?** The key follows from the Google account, which the console checks itself. What the API says about who signed in, and when, counts for nothing | `test_a_stranger_who_is_said_to_be_somebody_else_signs_as_themselves`, `test_swint_cannot_make_a_sign_in_fresh_or_long` |
| **Who made this cookie?** It carries that account and the time of the sign-in, under a seal whose key neither the browser nor the API has | `test_only_this_console_makes_a_cookie` |
| **Who is the operator?** One account, named in the console's own settings | `test_a_stranger_who_is_said_to_be_the_operator_gets_nothing_of_theirs`, `test_without_the_right_setting_nobody_is_the_operator` |
| **Does the session still hold?** The API says, for every request. It can end one, not make or lengthen one | `test_a_removed_or_signed_out_person_is_out_at_once` |

## On a machine with the runner (`client/swint`)
| What is decided | Code | Tests (`client/tests`) |
|---|---|---|
| **What may the console start?** Only what the machine's own file lists, within its limits. No program, path or command comes from the console | `runner_config.py`: `Setup`, `Listed`, `Designs` | `test_runner.py`: `test_launches_it_must_refuse`, `test_configs_it_must_refuse`, `test_who_can_change_what_it_runs` |
| **What may a run spend?** The gateway holds the provider's key, books the highest possible price before each call, and refuses beyond the cap. The program gets a token for this one run | `gateway.py`: `Gateway.hold`, `settle` | `test_gateway.py::test_the_cap`, `test_runner.py::test_the_cap_holds_whatever_the_program_says` |
| **Does it end?** Limits of time, and every process of a run is stopped | `runner_child.py`: `Child` | `test_runner.py`: `test_limits_of_time`, `test_nothing_is_left_behind` |

## In the key service (`keyservice/swint_keys`)
Stored keys of model providers ([stored-keys.md](stored-keys.md)). The service believes neither the API nor the console.

| What is decided | Code | Tests |
|---|---|---|
| **Who may store a key?** Only the accounts in the service's own settings, with a command that the console signed, once | `app.py`: `Service.signed`, `change` | `keyservice/tests/test_service.py`: `test_who_may_store_a_key`, `test_a_signed_command_counts_once` |
| **Does a key ever come back?** No request returns one | `app.py`: `Service.list` | `test_nothing_returns_a_key` |
| **Who gets a key?** Only a runner enrolled on the service itself, for a live launch that the console signed, once a run, sealed for that runner | `app.py`: `Service.deliver` | `test_what_a_delivery_needs`, `server/tests/test_stored_keys.py::test_a_stored_key_from_the_console_to_a_live_run` |
| **Can a record pass for another?** Each is bound to its project, provider and id | `store.py`: `bound`, `Store` | `test_a_record_cannot_pass_for_another`, `test_a_new_key_for_the_service` |

## Built, and not in use
The code is there and tested, but nothing in a release reaches it: the sandbox for launched agents (`sandbox.py`, `folders.py`,
`changes.py`). It would run each agent with a shell in gVisor, where it sees only the machine's own programs and the folders its owner listed.

## What we know is missing
- **The console shows what the API tells it.** An API that was taken over can mix up the names of a person's own sessions or show made-up text, and so
  lead them to write to the wrong one, or to write what they otherwise wouldn't. It stays within that person's own sessions.
- No sandbox: what swint starts or watches runs as the person's user.
- Pause and stop keep an agent from its next tool call. They don't hold back an agent that works around them.
- The database is not encrypted by swint. Who runs the server can read everything in it.
- Secrets are found by their form only.
- `swint` trusts the confirmed console completely within `-w` and `-x`. A console that was taken over can write to sessions started with them.
- Limits of requests are counted in each API process, not across several.
- Only the operator of a console can store keys of model providers until the outside review has covered it. How anybody else would
  enrol a runner with the key service is not settled, and the browser library that seals a key has had no independent audit that we
  found.
- The transport is as good as TLS. Only the signatures on commands are made to withstand a quantum computer (`crypto.md`).
- macOS and Windows are untested.
