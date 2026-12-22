-- A watch runs in the background now, so the console can end it (PROTOCOL.md, section 3.7). Each start of a watch has an id of its own, a ULID,
-- that it sends with every batch. The operator ends that one watch: a later one of the same session has another id and is not touched.
alter table runs add column watch_id text check (watch_id ~ '^[0-7][0-9A-HJKMNP-TV-Z]{25}$'),
                 add column watch_over text check (watch_over ~ '^[0-7][0-9A-HJKMNP-TV-Z]{25}$');
