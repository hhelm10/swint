# Workspaces: one for every person

Who signs in to the console sees and acts in a workspace of their own. Nobody sees anything of another one.

## What a workspace is
An **org** in the API, with its projects, keys, runs and control keys. Row-level security keeps orgs apart in the database
for every kind of request, so workspaces need no second mechanism.

- `people` is who has signed in, known by Google's id of the account (`sub`). Addresses can change or be given away.
- `members` says who belongs to which workspace. Today that is one person each way, held by two constraints. Several people
  in one workspace need only `one_person_each` dropped, and a way to add them.
- `may_sign_in` is the list. An entry belongs to the first account that uses it.

## Signing in
1. The console sends the person to Google and gets an identity token back.
2. It checks what the token says, and makes a random token of its own for the cookie. From that and its own key it derives a key for this one session.
3. `POST /v1/sign-in` hands in Google's token and the **hash** of the session's key, in one request. The console's own key
   has only the scope `signin`. It can do this and register a control key (below), and it can't name a workspace.
4. The API checks Google's signature, the client, the nonce, the times and `email_verified`. It takes each token once.
5. If the person is on the list, the API finds their workspace. The first time, it makes one, in the same transaction and
   under a lock, so two sign-ins at the same moment make one workspace.
6. From then on the session's key reads, operates and commands in that workspace, for 12 hours.

**Who it is and since when, the cookie says itself.** The console puts the Google account, the address and the time there at the sign-in, under a seal
that neither the browser nor the API can make. So the API's word decides only whether the session still holds, and in which workspace.

Nothing is stored in the console. The key is worked out again from the cookie for each request. So a copy of the database
opens nothing, and neither does the cookie without the console's key.

**A workspace with several projects.** The key of a session is for the whole workspace. `GET /v1/session` lists its projects, the oldest first, and
each request says in the header `Swint-Project` which one it is about, by its id. The API checks that the project is in the session's own
workspace. No other kind of key may send that header. A workspace with one project needs no header.

**The oldest project is the one without a name in the console's addresses** (`/runs/…`). Every other one is reached under `/in/<name>/`, with its name
in small letters and hyphens. So links stay the same when a project is added. Renaming a project changes its links.

## When it ends
Every use of a session's key checks that the session holds and that the person is still on the list.

| What happens | What it ends |
|---|---|
| Signing out | that session |
| `disallow EMAIL` | all their sessions. Their data stays, and is theirs again after `allow` |
| `end-sessions EMAIL`, or `--all` | those sessions. They can sign in again |
| 12 hours | that session |

Requests end at once. Open streams end within 30 seconds. Pages that need nothing from the API, such as the Demo, close
within 10 seconds. If the API doesn't answer, nobody gets anything.

If an address is taken off the list and later put back, the next account that uses it gets a workspace of its own. The
earlier one stays with the earlier account.

## The list
    python -m swint_server.admin allow EMAIL               # a workspace of their own, made at their first sign-in
    python -m swint_server.admin allow EMAIL --org NAME    # an org that exists and is nobody's yet
    python -m swint_server.admin disallow EMAIL
    python -m swint_server.admin end-sessions EMAIL        # or --all
    python -m swint_server.admin people                    # who; with --log, what happened

A change counts from the next request on. The log never holds a token, a key or a hash of one.

## Signing commands
Each person has a control key of their own, so a machine that pinned one takes nothing that somebody else clicked. The console
derives its seed with HKDF-SHA-256 from one master seed and the person's Google account (issuer and `sub`), not from anything the API says. It registers the public half at a sign-in,
and only the first one counts. A further key needs the admin CLI.

Changing the master seed changes every one of these keys. The machines then have to pin the new ones, so keep the seed.

## The operator of a console
The operator's session uses its own key, like everybody else's. One thing differs: their commands are signed with the control key
in the console's settings, because machines pinned it before there were sign-ins. Who the operator is, `SWINT_WEB_OPERATOR` says:
a SHA-256 of their Google account, which the console logs at each sign-in. It never decides by an address, nor by what the API says.

A console without an operator needs neither `SWINT_WEB_OPERATOR` nor `SWINT_CONTROL_SEED`. With only one of the two it does not start.

## Settings
| Service | Variable | What it is |
|---|---|---|
| API | `GOOGLE_CLIENT_ID` | The console's Google client. Not secret. Without it nobody can sign in |
| Console | `SWINT_SIGNIN_KEY` | **Secret.** Its own key. Changing it signs everybody out |
| Console | `SWINT_WEB_SEED` | **Secret.** The master seed, base64 of 64 random bytes. The control keys and the seal of the cookies come from it, so changing it also signs everybody out |
| Console | `SWINT_WEB_OPERATOR` | Who the operator is, as above. Without it nobody is. Set together with the next one, or not at all |
| Console | `SWINT_CONTROL_SEED` | **Secret.** The operator's control key. Machines have pinned its public half |
