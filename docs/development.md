# From nothing to all tests

Everything here runs on one Linux machine, without an account anywhere and without a model. It was followed as it stands in a new clone with an empty
home, on Python 3.10, Node 24 and Postgres 18, except for the two lines with Docker, as that machine has none. Where trust ends, and which code decides it: [trust.md](trust.md).

You need `git`, `openssl`, Python 3.10 or newer with `venv` (the client alone works from 3.9 on; on Debian and Ubuntu `venv` is the package
`python3-venv`), Postgres 16 or newer, and Node for the OpenClaw plugin. OpenClaw itself needs Node 24.16 or newer, which is what
`package.json` asks for; the plugin's tests alone also passed on Node 22.24.

## Install
    git clone https://github.com/hhelm10/swint.git && cd swint
    python3 -m venv .venv && . .venv/bin/activate
    pip install -e './client[dev]' -r server/requirements-dev.txt -r spec/requirements-dev.txt

## A database
The server and its tests need a Postgres that they may fill, and its superuser. The tests make workspaces, roles and databases with new names
each time and leave most of them there, so take a Postgres that holds nothing else. They pass again on the same database. With Docker:

    docker run -d --name swint-pg -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=throwaway postgres:18

Any other Postgres does too. The passwords below are for such a database only:

    export SWINT_TEST_SUPERUSER_DSN=postgresql://postgres:throwaway@127.0.0.1:55432/postgres
    export SWINT_APP_PASSWORD=throwaway-app
    export SWINT_OWNER_DSN=postgresql://swint:throwaway-owner@127.0.0.1:55432/swint
    export SWINT_APP_DSN=postgresql://swint_app:throwaway-app@127.0.0.1:55432/swint

This creates the two roles, the database and its tables. It can be run again at any time:

    (cd server && SWINT_SUPERUSER_DSN=$SWINT_TEST_SUPERUSER_DSN python -m swint_server.bootstrap true)

## All tests
    (cd client && python -m pytest -q tests)
    (cd server && python -m pytest -q tests)
    python -m pytest -q spec
    python -m pytest -q collectors/ai_village/tests
    (cd keyservice && python -m pytest -q tests)
    (cd plugins/openclaw && npm test)

None of them calls a model or another service. A few of the client's tests are skipped where the machine can't run them, and say why with `-rs`.

`python3 scripts/check-links.py` finds links that lead nowhere, in Markdown and in the names of docs that code and comments give.
With `--web` it also asks each https link in Markdown once.

The positions worker has packages of its own, so it gets its own environment:

    python3 -m venv .venv-positions
    .venv-positions/bin/pip install --no-deps -r workers/positions/requirements.txt
    .venv-positions/bin/pip install pytest
    (cd workers/positions && ../../.venv-positions/bin/python -m pytest -q tests)

Without the model in `SWINT_MODEL_DIR` this tests the sums only. `workers/positions/Dockerfile` says where the model comes from.

## Before a release
1. All tests above, the client's on the oldest and the newest Python it supports (3.9 and 3.12). `spec/test_spec.py` and the
   client's `tests/test_schema_copy.py` check that `spec/swarm.schema.json` and `client/swint/swarm.schema.json` are the
   same file; `tests/test_doc_paths.py` that every file a doc names exists.
2. `python3 scripts/check-links.py`.
3. `scripts/upgrade-test.py`: an upgrade from the last release to this one, with a watch and a runner that keep running
   (it says what it needs). With `--git`, the same for a git install: a new commit with the same version must arrive,
   as `swint upgrade` compares commits there, not versions.

## Formatting
The layout of the code isn't a matter of taste here: a program decides it. Lines have at most 120 characters. Before a commit:

    ruff format .
    npx prettier@3.10.3 --write "plugins/openclaw/**/*.ts"

`ruff.toml` and `.prettierrc.json` hold the settings. `ruff` came with `client[dev]`, in the one version that the settings ask for. Both leave texts
as they are, also long ones. A comment that doesn't fit at the end of its line goes above it.

## Run the server
The client talks HTTPS only, also to this machine, so the server gets a certificate from a private authority of its own:

    scripts/make-cert.sh 127.0.0.1 .tls
    (cd server && python -m uvicorn swint_server.app:app --host 127.0.0.1 --port 8443 --ssl-keyfile ../.tls/server.key --ssl-certfile ../.tls/server.crt)

In a second terminal, with the same environment and variables, make a workspace, a project, and a key that may send. The key is shown only once, so it goes into a file:

    cd server
    python -m swint_server.admin create-org dev
    python -m swint_server.admin create-project dev trial
    (umask 077; python -m swint_server.admin create-key dev laptop --scopes ingest --project trial > ../.tls/key)
    cd ..

Then send something:

    export SWINT_URL=https://127.0.0.1:8443 SWINT_CA=$PWD/.tls/ca.crt SWINT_API_KEY=$(cat .tls/key)
    python -c 'import swint
    with swint.init(name="first") as run: run.agent("a1").output("hello")'
    swint                           # the sessions on this machine; `swint SESSION_NAME` streams one

`swint` lists the sessions of the harnesses on this machine, so the run `first` is not there. It is in the API. The console is a separate program
and not in this repository. What it shows comes from the API, which a key with the scope `read` can ask too, here for `first`:

    (cd server; umask 077; python -m swint_server.admin create-key dev reader --scopes read --project trial > ../.tls/read)
    curl -s --cacert .tls/ca.crt -H "Authorization: Bearer $(cat .tls/read)" https://127.0.0.1:8443/v1/runs
    curl -s --cacert .tls/ca.crt -H "Authorization: Bearer $(cat .tls/read)" https://127.0.0.1:8443/v1/runs/ID/events

`docker compose` (after `scripts/init-env.sh`) starts the same server with a database, over plain HTTP on this machine only: for looking at the API with
`curl`, not for the client. For a real server, build `server/Dockerfile`, which lists the variables it needs, and put
something that does HTTPS in front of it. `scripts/install-native.sh` sets up our own development machine, and was tried only there.

## Where things are
| Folder | What it is |
|---|---|
| `client/swint` | the `swint` command and Python package: watching sessions, taking commands, the runner and the gateway |
| `server/swint_server` | the API; `migrations/` has the tables and who may touch them |
| `spec` | the format of a swarm, with examples |
| `plugins/openclaw` | what OpenClaw needs to be watched |
| `collectors/ai_village` | watches a public group of agents |
| `workers/positions` | places the agents of a finished run on a map |
| `keyservice` | would store providers' keys. Built and tested, not in use |
| `docs` | `trust.md` first; `design-*.md` say why a part is as it is |
