- `rfc8032_ed25519.json`: the Ed25519 test vectors of RFC 8032, section 7.1.
- `wycheproof_ed25519.json`: `testvectors_v1/ed25519_test.json` from https://github.com/C2SP/wycheproof at commit
  `cb2308fa39a7451e03405ef4796d62dc9924d82d`, unchanged. Apache License 2.0, see `LICENSE-wycheproof`.
- `wycheproof_mldsa65.json.gz`: `testvectors_v1/mldsa_65_verify_test.json` from the same commit, compressed. Same licence.
- `command_v2.json`: one signed command, checked by the client's and the server's tests.

Only the tests use these; they are not part of the installed package.
