-- What the person who watches a session lets the console do with it, and when the watch last said so (docs/design-watch.md).
alter table runs add column allows text[] not null default '{}', add column allows_at timestamptz;
