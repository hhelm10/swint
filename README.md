# swint

Manage and monitor your swarms in real time. You start a watch on a session of Claude Code,
Codex, Antigravity CLI, OpenCode or OpenClaw, and it streams to the console. With your permission, the console can also write to the
agent, or pause and stop it, with commands that your machine checks. Agents run where you already run them, and their model keys
stay there too, unless you choose to store one in swint ([docs/stored-keys.md](docs/stored-keys.md)).

## Install
With uv or pipx. Both put the `swint` command in their folder for commands (`~/.local/bin` on Linux and macOS):

    uv tool install swint
    pipx install swint       # or this

It needs Python 3.9 or newer. If your shell then can't find `swint`, run `uv tool update-shell` (or `pipx ensurepath`) once and open
a new terminal. For themarc.ai this client is all you need: it holds the `swint` command and the Python SDK.

| Platform | Read (`-r`) | Message and connect (`-w`) | Pause and stop (`-x`) | Runner |
|---|---|---|---|---|
| Linux | Yes | Yes | Yes | Yes |
| macOS | Untested | Untested | Untested | Untested |
| Windows | Untested, in the foreground only | No | No | No |

What the console can do also depends on the agent: see [client/README.md](client/README.md#letting-an-operator-step-in).

## Use
    swint                           # connect this machine and add agents to a swarm
    swint -r SESSION_NAME           # the console can read
    swint -w SESSION_NAME           # it can also send messages, and connect it with other agents (default)
    swint -wx SESSION_NAME          # it can also pause and stop

SESSION_NAME is the session's name or id. Without `-r`, `-w` or `-x`, the console can read and send messages if you connected this
machine in the browser; with a key made by hand, it can only read. The first time, swint asks to connect this machine and gives you a link to confirm in the console. `--dry-run`
shows what would be sent, without sending. By default, swint masks secrets it recognizes on your machine before sending text. It
can miss passwords written in plain sentences. With `--capture metadata`, it sends lengths in place of message, command
and output text. With `--capture full`, swint sends captured text unmasked and uncut, except what a wait is about, cut to 200
characters. The hidden
reasoning of models is never sent. For recognized attachments, swint sends the media type and, when available, byte
count and SHA-256 fingerprint. Identical files can be recognized across uploads.
More commands and options: [client/README.md](client/README.md).

**What swint sees and can do, and what it can't protect against: [SECURITY.md](SECURITY.md).** Read it before you let the console
send messages, which an agent takes as yours.

## More
- **From a checkout:** `uv tool install ./client` in the top folder. To update: `uv tool upgrade swint` or `pipx upgrade swint`.
- **How the client and the server talk:** [PROTOCOL.md](PROTOCOL.md), exact enough to write a client of your own.
- **Where trust ends, with the code that decides and its tests:** [docs/trust.md](docs/trust.md).
- **Install, run the server and all tests from nothing:** [docs/development.md](docs/development.md).
- **Swarms, and launching them from the console on a machine of yours:** [docs/swarms.md](docs/swarms.md) and
  [docs/runner.md](docs/runner.md).

## Layout
- `client/` the `swint` Python package and command. Its one dependency is `cryptography`, which checks signed commands.
  [client/swint/MODULES.md](client/swint/MODULES.md) says what each of its modules is.
- `server/` the API: FastAPI and Postgres, with row-level security for each workspace. Events are only ever added.
- `keyservice/` keeps the keys of model providers that people store for launched runs, apart from the API
  ([docs/stored-keys.md](docs/stored-keys.md)).
- `plugins/openclaw/` the plugin that lets swint watch an OpenClaw assistant.
- `workers/positions/` puts the agents of finished runs on a map. `collectors/ai_village/` streams the public AI Village.
- `spec/` the saved form of a swarm design ([docs/swarm-spec.md](docs/swarm-spec.md)). `web/` code that the console shares with tests.
- `scripts/` making keys and certificates, and installing the service on one Linux machine.

## Running the server
These steps are for running swint yourself.

- `server/Dockerfile` and `server/railway.json` run the API in a container, for example on Railway. The variables it needs are listed at
  the top of the Dockerfile. It serves plain HTTP on `$PORT`, so put it behind a proxy that does HTTPS.
- `docker-compose.yml` is for local development on localhost only: `scripts/init-env.sh`, then `docker compose up -d --build`.
- `scripts/install-native.sh <bind-ip>` installs the service with Postgres and systemd, HTTPS only on port 8443. It is for our own
  development machine and tried only there. The client then logs in with `--url https://<host>:8443 --ca ca.crt`, where `ca.crt` is the
  public certificate of its private CA (`/opt/swint/ca.crt` on the server).

The client refuses plain HTTP, certificates it can't check, and redirects.

### Keys
Keys are made on the server and printed once:

    docker compose exec -T api python -m swint_server.admin create-org ORG
    docker compose exec -T api python -m swint_server.admin create-project ORG PROJECT
    docker compose exec -T api python -m swint_server.admin create-key ORG NAME --scopes ingest --project PROJECT

To register a key without it ever passing through the server's shell, make it where it will be used and send only its public half
(a prefix and a hash):

    python3 scripts/new-key.py keyfile                     # writes the key to keyfile, prints PREFIX:SHA256
    ... python -m swint_server.admin create-key ORG NAME --scopes ingest --project PROJECT --public PREFIX:SHA256

Scopes: `signin` (a console hands in sign-ins, and nothing else), `ingest` (write events, project keys only), `listen` (receive
commands), `broker` (also report exact edges), `runner` (start launched swarms, project keys only), `read`, `operate`, `control`. All of
them: [PROTOCOL.md](PROTOCOL.md), section 2.

### People
Whoever signs in to the console gets a workspace of their own, made at their first sign-in ([docs/workspaces.md](docs/workspaces.md)):

    ... python -m swint_server.admin allow EMAIL           # disallow EMAIL, end-sessions EMAIL, people [--log]

## License
MIT. Developed by The MARC.
