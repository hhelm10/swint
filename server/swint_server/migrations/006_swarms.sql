-- Swarms: a name for a set of runs, and what their agents did to each other across runs.
create table swarms (
  project_id uuid not null references projects(id),
  id text not null,
  org_id uuid not null references orgs(id),
  name text,
  created_at timestamptz not null default now(),
  primary key (project_id, id)
);
insert into swarms (project_id, id, org_id) select distinct project_id, swarm, org_id from runs where swarm is not null;

alter table runs add column swarm_by text;                -- the operator who put the run in its swarm, or took it out; a watcher no longer changes it
create index runs_swarm on runs (project_id, swarm) where swarm is not null;

-- One use of another agent's session, as the client read it from a tool call. Where it led is worked out when it is read, so a run
-- that reports later still gets its edges. Append-only, like events.
create table edges (
  project_id uuid not null,
  id text not null,
  org_id uuid not null references orgs(id),
  run_id text not null,
  agent_id text,
  ts timestamptz not null,
  kind text not null check (kind in ('delegates', 'messages', 'observes', 'shares-store')),
  host text,                                              -- null: the machine the run itself is on
  session text,                                           -- null: only the machine is known
  via text,
  evidence text,                                          -- id of the event it was read from
  failed boolean not null default false,
  primary key (project_id, id),
  foreign key (project_id, run_id) references runs(project_id, id)
);
create index edges_run_ts on edges (project_id, run_id, ts);

do $$
declare t text;
begin
  foreach t in array array['swarms', 'edges'] loop
    execute format('alter table %I enable row level security', t);
    execute format('alter table %I force row level security', t);
    execute format($p$create policy tenant on %I using (org_id = nullif(current_setting('app.org_id', true), '')::uuid)
                    with check (org_id = nullif(current_setting('app.org_id', true), '')::uuid)$p$, t);
  end loop;
end $$;
grant select, insert, update on swarms to swint_app;
grant select, insert on edges to swint_app;
