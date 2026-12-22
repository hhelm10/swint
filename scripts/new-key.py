#!/usr/bin/env python3
"""Make a swint key on the machine that will use it.  python3 scripts/new-key.py FILE
Writes the key to FILE (mode 600, never overwritten) and prints PREFIX:SHA256, which is safe to share, for
`python -m swint_server.admin create-key ... --public PREFIX:SHA256`."""

import hashlib
import os
import secrets
import sys

if len(sys.argv) != 2:
    sys.exit(__doc__)
prefix, secret = secrets.token_hex(4), secrets.token_urlsafe(32)
try:
    fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
except FileExistsError:
    sys.exit(f"{sys.argv[1]} already exists")
with os.fdopen(fd, "w") as f:
    f.write(f"swint_{prefix}_{secret}\n")
print(f"{prefix}:{hashlib.sha256(secret.encode()).hexdigest()}")
