-- Envelope version 2: every command carries an Ed25519 and an ML-DSA-65 signature. Version 1 was never used; if a version 1 key
-- or command does exist, this stops here instead of deleting it.
alter table control_keys drop constraint control_keys_public_check;
alter table control_keys add constraint control_keys_public_check check (octet_length(public) = 1984);   -- Ed25519, then ML-DSA-65
alter table commands drop column sig;
alter table commands add column sigs jsonb not null;
