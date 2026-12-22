-- swint core schema. Every tenant table carries org_id and is guarded by row-level security:
-- the app connects as swint_app and sets app.org_id per transaction, so a query can only
-- ever see its own org's rows. Events are append-only: swint_app may insert and read them,
-- never update or delete.

create extension if not exists pgcrypto;

do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'swint_app') then
    create role swint_app nologin;
  end if;
end $$;

create table orgs (
  id uuid primary key default gen_random_uuid(),
  name text not null unique,
  created_at timestamptz not null default now()
);

create table projects (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null references orgs(id),
  name text not null,
  capture text not null default 'redacted' check (capture in ('metadata', 'redacted', 'full')),
  created_at timestamptz not null default now(),
  unique (org_id, name)
);

-- key = swint_<prefix>_<secret>; only sha256(secret) is stored
create table api_keys (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null references orgs(id),
  project_id uuid references projects(id),
  name text not null,
  prefix text not null unique,
  hash bytea not null,
  scopes text[] not null,
  created_at timestamptz not null default now(),
  revoked_at timestamptz
);

create table runs (
  project_id uuid not null references projects(id),
  id text not null,
  org_id uuid not null references orgs(id),
  name text,
  swarm text,
  config jsonb,
  status text not null default 'running',
  started_at timestamptz not null,
  last_event_at timestamptz,
  ended_at timestamptz,
  primary key (project_id, id)
);

create table agents (
  project_id uuid not null,
  run_id text not null,
  id text not null,
  org_id uuid not null references orgs(id),
  name text,
  role text,
  model text,
  harness text,
  kind text not null default 'instrumented' check (kind in ('instrumented', 'observed')),
  capabilities jsonb,
  first_seen timestamptz not null,
  last_seen timestamptz not null,
  primary key (project_id, run_id, id),
  foreign key (project_id, run_id) references runs(project_id, id)
);

create table events (
  project_id uuid not null,
  id text not null,
  org_id uuid not null references orgs(id),
  run_id text not null,
  agent_id text,
  seq bigint generated always as identity,
  ts timestamptz not null,
  kind text not null,
  parent_id text,
  payload jsonb,
  refs jsonb,
  received_at timestamptz not null default now(),
  primary key (project_id, id),
  foreign key (project_id, run_id) references runs(project_id, id)
);
create index events_run_seq on events (project_id, run_id, seq);
create index events_agent_ts on events (project_id, run_id, agent_id, ts);

create table audit (
  id bigint generated always as identity primary key,
  org_id uuid not null references orgs(id),
  project_id uuid,
  actor text not null,
  op text not null,
  target jsonb,
  detail jsonb,
  at timestamptz not null default now()
);

-- row-level security on every tenant table
do $$
declare t text;
begin
  foreach t in array array['projects', 'api_keys', 'runs', 'agents', 'events', 'audit'] loop
    execute format('alter table %I enable row level security', t);
    execute format('alter table %I force row level security', t);
    execute format($p$create policy tenant on %I using (org_id = nullif(current_setting('app.org_id', true), '')::uuid)
                    with check (org_id = nullif(current_setting('app.org_id', true), '')::uuid)$p$, t);
  end loop;
end $$;

grant usage on schema public to swint_app;
grant select on projects to swint_app;
grant select, insert, update on runs, agents to swint_app;
grant select, insert on events, audit to swint_app;

-- key lookup happens before the org is known, so it runs as the owner and returns one key's row only
create function swint_auth_key(p text)
returns table (id uuid, org_id uuid, project_id uuid, hash bytea, scopes text[])
language sql stable security definer set search_path = public as $$
  select id, org_id, project_id, hash, scopes from api_keys where prefix = p and revoked_at is null
$$;
revoke all on function swint_auth_key(text) from public;
grant execute on function swint_auth_key(text) to swint_app;
