# Provider keys stored in swint

People can store a model provider's key in the console, as in OpenRouter. swint keeps it encrypted and hands it to a runner
for one live run. For now this works for OpenRouter keys.

**Until the outside security review has covered it, only the operator of a console can store keys.** The key service enforces
that itself, with `SWINT_KEYS_PEOPLE`, not the console.

The parts: the key service (`keyservice/`), the API between it and the rest (`server/swint_server/stored.py`), the runner's part
(`client/swint/runner.py`, `client/swint/sealed.py`) and the console's page.

## Two ways to give agents a key
`swint key add` stays (`gateway.md`), and **a key on the machine wins over a stored one**. With it, swint never sees the key.

| | `swint key add`, on the machine | Stored in swint |
|---|---|---|
| Where | `~/.config/swint/keys.env`, as plain text | In the key service, encrypted |
| Who can read it | That user account, so also every program it runs outside a sandbox, and the machine's administrator | See the table below |
| Providers | OpenRouter, OpenAI, Anthropic, Google | OpenRouter |
| Removing | `swint key remove`, then revoke it at the provider | On the page, then revoke it at the provider |

Either way the agents' programs get only a token for the runner's gateway, never the key.

## The key service
A small service of its own, `swint-keys`, is the only place that can decrypt a key. It has no public address, its own credentials, and
no access to the database. The API and the console have no secret that opens a key.

- **Where the keys are:** on the service's own small volume, not in Postgres. So a copy of the database contains no keys, not even
  encrypted ones.
- **Encryption:** each stored key gets a data key of its own, and the service's key wraps that data key. Both steps use AES-256-GCM,
  bound to project, provider and the key's id, so a record can't be passed off as another.
- **The service's key** is a sealed variable of the service where it runs: once sealed, the hosting's dashboard, command line and API
  don't show it. It is not on the volume, so a copy of the volume alone opens nothing.
- **Going out:** it can reach only the fixed addresses of the providers, for the free test of a key.

| Who could read stored keys | |
|---|---|
| Someone with the database or its backups, and the secrets of the API and the console | No |
| Someone with a copy of the key service's volume | No, without its variables |
| Someone who takes over the API | No. They can stop deliveries |
| Someone who takes over the console | Not the stored ones directly. They get each key typed from then on, and can start runs with stored keys on enrolled runners, within those runners' limits |
| Someone who takes over the key service, or who can deploy to it or open a shell in it. That includes the hosting account and the token used for deployments | **Yes, all of them** |
| Someone with the runner's user account on its machine | The keys delivered there while a run uses them |

The fifth row is the price of this choice. It is why a spending limit at the provider is still needed.

## Adding a key
1. The browser seals the key for the key service's public key (HPKE with X-Wing). So the proxy in front, the console's server and their
   logs carry only a sealed blob. It does not help against a console that serves changed JavaScript.
2. The console signs the request, as it does a launch, and only after a sign-in in the last 8 hours. So do replacing and removing.
3. The service checks the signature itself, makes the provider's free test call, and stores the key. It refuses what `swint key add`
   refuses, such as a management key.

**Write-only:** no request returns a key. Shown afterwards are provider, label, last four characters, when added and last used, which
runners may use it, and limit and use where the provider tells.

## Handing it to a run
1. The owner of the machine allows it in `runner.json`: `"stored_keys": ["openrouter"]`. It is off by default. The runner then has a key
   pair, and its public key is enrolled with the key service (below).
2. After accepting a **live** run, the runner asks through the API for the providers that the run needs and for which the machine has no
   key.
3. The service checks the launch's own signature, that the runner named in it is enrolled, that the key may be used there, and that this
   run hasn't had it yet. It doesn't take the API's word for any of these.
4. It seals the key for that runner's public key, bound to the run. The API carries only the blob. An API that was taken over and invents
   an acceptance gains nothing, because only the named runner can open it.
5. The gateway keeps the key in memory until the run ends. It is not written to disk. The program sees only the gateway's token.

The API, not the console, says what a key is to be sealed for. The console compares that with its pin, so an API that was taken over
can't have a key sealed for itself.

A dry run never gets a key. If the key service can't be reached, a live run that needs it is refused before anything starts. Runs under
way go on.

## Enrolling a runner
Enrolling decides where keys can go, so it needs a command on the key service itself, not only the console. A console that was taken
over can't send stored keys to a machine of its own. `swint runner` prints the command at its start, with its fingerprint in it:

    python -m swint_keys enroll PROJECT RUNNER SHA256

`python -m swint_keys withdraw PROJECT RUNNER` takes it back, and `python -m swint_keys list` shows who is enrolled.

**Not settled: how a user outside the operator would enrol a runner.** They can't run a command on the key service, and a console that
was taken over must not be able to do it alone. That has to be settled before anyone but the operator stores a key.

## Limits and the log
- **Which runners** may use a key is chosen when it is added. None by default.
- **A spending limit for each key** is optional, for example $20 a month. The service counts a live run at its full cap from its start,
  and at its real cost afterwards, as the runner does for its daily limit. So the limit holds across machines: what is left goes along
  with the key, and the gateway enforces it. A key that is also used outside swint needs the limit at the provider.
- **The audit log** gets a line for every adding, replacing, removing and change of rules, with who did it, and one for every delivery,
  with key id, run and runner. The service also writes these to its own log, in case the API is not telling the truth. Never any part of
  the key beyond the last four characters.

## Rotation, backups and removal
A provider's key can always be made again, so losing a stored key is a nuisance, while a forgotten copy is a danger.
- **No backups of the volume.** If the volume or the service's key is lost, people add their keys again. Until then, only runs with a key
  on the machine start.
- **The service's key** is made in the operator's own terminal, where one command draws 32 random bytes and pipes them into the variable.
  It is never shown, written to a file or passed to an agent's session, and it is sealed before the first key is stored. The service logs
  only a short fingerprint of it. There is no other copy.
- **Rotating the service's key:** there are two places for it, A and B. The new one goes into the free place, and
  `SWINT_KEYS_SECRET_USE` says that it counts from now on. The service wraps every data key again at its start, and then the old one is
  deleted. Stored keys are not decrypted, shown or changed by this. Once a year, and at once after a suspected leak. After a leak, the
  provider keys must be replaced too.
- **Removing a key** deletes its record and its data key. Nothing is left in database backups, as it never was there. If the hosting kept
  a copy of the volume after all, it opens only with the service's key of that time, and no longer after the next rotation. Runs under way
  keep the key until they end, or can be stopped. The page says: "This deletes it from swint. Revoke it at the provider too."

## Settings
| Where | Name | What it is |
|---|---|---|
| Key service | `SWINT_KEYS_SECRET_A`, `SWINT_KEYS_SECRET_B` | **Secret**, sealed. 64 hex digits. One of them is the service's key, the other is empty but for a change |
| Key service | `SWINT_KEYS_SECRET_USE` | `A` (unless set) or `B`: which one counts |
| Key service and API | `SWINT_KEYS_TOKEN` | **Secret**, shared by these two. It lets the API ask, and opens nothing |
| Key service | `SWINT_KEYS_PINS` | The pin of the console's control key, as in `runner.json` |
| Key service | `SWINT_KEYS_PEOPLE` | The accounts that may store keys |
| Key service | `SWINT_KEYS_FOLDER` | Where its volume is mounted: `/data` unless set |
| API | `SWINT_KEYS_URL` | Where the key service is: `https`, or inside the hosting's private network |
| Console | `SWINT_KEYS_PIN` | The key service's own public key, from `python -m swint_keys pin`. Without it the page only lists keys on machines |
| Machine | `"stored_keys": ["openrouter"]` in `runner.json` | Its owner takes stored keys for these providers |
