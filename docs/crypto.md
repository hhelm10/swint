# Cryptography in swint

Goal: post-quantum cryptography wherever we can choose it. Measured on 2026-12-18 unless marked otherwise.

Two different risks:
- **Recorded now, read later.** Traffic protected only by a classical key exchange can be stored today and decrypted once a large quantum
  computer exists. Transcripts stay sensitive for years, so this matters now.
- **Forged later.** A classical signature or certificate can be forged only once such a computer exists. This matters for anything still
  trusted by then, such as a pinned control key.

Hashes and symmetric ciphers at the sizes used here (SHA-256, AES-256) are considered safe against both.

## Every use

| Where | What is used | Quantum-safe? | Whose choice |
|---|---|---|---|
| Client, browser to Railway's edge | TLS 1.3, AES-256-GCM. The edge accepts X25519MLKEM768 and also plain X25519 | Key exchange: yes, if the caller offers the hybrid (see "Runtimes") | Edge: Railway. Caller: the machine's TLS library |
| Certificates on those connections | ECDSA P-256 or RSA-2048 | No. Can be forged later, not recorded now | Public certificate authorities and Railway |
| Between Railway services | WireGuard: X25519, ChaCha20-Poly1305 | No, unless Railway adds a post-quantum pre-shared key; we have no sign that it does | Railway. Ours to fix with hybrid TLS inside it, which Postgres 18 and Caddy can do; not done yet |
| API to Postgres | The driver's default: TLS if the server offers it, certificate not checked, inside WireGuard. The driver bundles OpenSSL 3.3.1, which has no hybrid | No | Ours: a driver built with OpenSSL 3.5 or later |
| Panel to Google sign-in | TLS 1.3. Google accepted a connection with our test client's default, hybrid-first groups | Key exchange: expected yes from the current container image; not measured there | Google, and our base image |
| Google's identity token | Signed with RSA-2048. The API checks the signature with Google's public keys. Each token works once, and for an hour at most | No, but a forgery only helps while it is fresh | Google |
| API keys | Random, stored as SHA-256 | Yes | Ours |
| Panel sessions | Random 256-bit token in a cookie, stored nowhere, with who signed in and when. HMAC-SHA-256 seals both, under a key from the master seed (HKDF-SHA-256, label `swint-web-cookie-v1`). The session's API key is HMAC-SHA-256 of it under the console's own key; the API has its SHA-256 | Yes | Ours |
| Control key of a person | Its 64-byte seed is HKDF-SHA-256 of the console's master seed and the person's Google account, label `swint-control-seed-person-v1`. The operator's is a seed of its own | Yes | Ours |
| Sign-in state, nonce, PKCE | Random 256-bit values, SHA-256 | Yes | Ours |
| A provider's key on its way to the key service, and from there to a machine | HPKE (RFC 9180) with X-Wing: X25519 and ML-KEM-768 together, HKDF-SHA-256, AES-256-GCM. Bound to project, provider and id, and on the way out also to run and machine | Yes | Ours (`stored-keys.md`) |
| A stored provider's key | AES-256-GCM under a data key of its own, which the key service's key wraps in the same way | Yes | Ours |
| Command signatures | Ed25519 and ML-DSA-65 (FIPS 204), both required, see below | Yes | Ours |
| Approval binding, key ids | SHA-256 | Yes. A key id is shortened to 64 bits, so it is only a label | Ours |
| Transcripts in the database and its backups | Not encrypted by swint. Whether and how Railway encrypts its disks is not confirmed | Unknown | Railway; payload encryption would be ours |
| Self-hosted certificates (`scripts/make-cert.sh`) | ECDSA P-256 | No, as for other certificates | Ours, once clients can check ML-DSA certificates |

## Runtimes
The client uses the TLS library Python was built with. OpenSSL 3.5 and later offers X25519MLKEM768 first by default, so on those machines the
client already prefers it and needs no code. Older versions don't have it, and swint cannot add it.

| Runtime | OpenSSL | Hybrid |
|---|---|---|
| Debian 13, and `python:3.x-slim` images based on it | 3.5.9 | yes |
| python.org installer for macOS, Python 3.14 | 3.5.10 | yes |
| Node 22.24 | 3.5.10 | yes, measured against Railway's edge |
| Debian 12, and `slim-bookworm` images | 3.0.20 | no |
| Ubuntu 22.04 | 3.0.2 | no |

Other Python builds are not checked yet. To see a machine's version: `python3 -c "import ssl; print(ssl.OPENSSL_VERSION)"`.

Python can set or report the group only from 3.15 (`SSLContext.set_groups`, `SSLSocket.group`). So the client can say "this machine can" from the
OpenSSL version, but before 3.15 it cannot say what a connection used. A connection without the hybrid still works; refusing it would lock out most
machines, so that should be an option, not the default.

## Command signatures
A command is accepted only if **both** an Ed25519 and an ML-DSA-65 (FIPS 204) signature over the same bytes are valid. Breaking one is not enough.

**Library:** `cryptography` (pyca). Version 51.0.1 from PyPI bundles OpenSSL 4.1.1 and has ML-DSA-65; support for it in the PyPI wheels began with
48.0. The server already uses it. Licence: Apache-2.0 or BSD-3-Clause, fine beside MIT.

**How it works:**
- `cryptography` comes with every install of the client. Sending events doesn't use it. Where it can't be imported, `swint` refuses to take
  commands and says why; it never falls back to one signature.
- The library checks the Ed25519 half too, so we have no signature code of our own.
- The envelope is version 2: `{"v": 2, "key", "payload", "sigs": {"ed25519", "ml-dsa-65"}}`, with `swint-command-v2` as the signed prefix.
  Version 1, with Ed25519 alone, was never used and is refused. A later algorithm means version 3, and a client accepts only versions it knows.
- A full public key is about 2,600 characters, too long to copy by hand. The operator pins `swint-control-v2:<SHA-256 of both public keys>`. The API can
  then supply the keys themselves, because a substitute would not match.
- The panel backend keeps two 32-byte seeds in one variable, and logs the pin when it starts.
- Tests: the RFC 8032 vectors, and Wycheproof's for Ed25519 and for ML-DSA-65 (210 each).

## Outside our control
Certificate authorities, Railway's edge and private network, Google, and the OpenSSL a user's Python was built with. If Railway's edge ends the TLS
connection, Railway can read what passes through it, whichever algorithms are used. Only encrypting payloads before they leave the agent's machine
would change that.
