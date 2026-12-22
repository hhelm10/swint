-- What a broker saw pass between two agents of one run. Only a key with the scope `broker` can report it, so it is exact, unlike
-- `edges`, which a watcher reads from tool calls. Append-only, like events.
create table exact_edges (
  project_id uuid not null,
  id text not null,
  org_id uuid not null references orgs(id),
  run_id text not null,
  ts timestamptz not null,
  from_agent text not null,
  to_agent text not null check (to_agent <> from_agent),
  kind text not null check (kind in ('messages', 'shares-store', 'forks')),
  store text,                                             -- shares-store: from_agent wrote this version, to_agent read it
  key text,
  version text,
  evidence text,                                          -- id of the event that caused it
  receipt text,                                           -- id of the event at the other end
  refused text,                                           -- why the broker did not let it through
  primary key (project_id, id),
  foreign key (project_id, run_id) references runs(project_id, id),
  check ((kind = 'shares-store') = (store is not null and version is not null)),
  check (kind = 'shares-store' or (store is null and key is null and version is null))
);
create index exact_edges_run_ts on exact_edges (project_id, run_id, ts);
alter table exact_edges enable row level security;
alter table exact_edges force row level security;
create policy tenant on exact_edges using (org_id = nullif(current_setting('app.org_id', true), '')::uuid)
  with check (org_id = nullif(current_setting('app.org_id', true), '')::uuid);
grant select, insert on exact_edges to swint_app;
