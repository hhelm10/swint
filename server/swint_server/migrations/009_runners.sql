-- Launching a run from the console on a machine of the operator's (docs/runner.md).
create table runners (
  project_id uuid not null references projects(id),
  name text not null,
  org_id uuid not null references orgs(id),
  key_id uuid not null references api_keys(id),           -- the key it registered with; another one cannot use the name while that works
  about jsonb not null,                                   -- what it says it can run, and its limits
  registered_at timestamptz not null default now(),
  seen_at timestamptz not null default now(),
  primary key (project_id, name),
  unique (project_id, key_id)
);

create table launches (
  project_id uuid not null references projects(id),
  run_id text not null,
  org_id uuid not null references orgs(id),
  command_id text not null,
  runner text not null,
  template text not null,
  template_sha256 text not null,
  name text not null,
  mode text not null check (mode in ('live', 'dry-run')),
  usd double precision,
  minutes double precision not null,
  by text not null,
  state text not null default 'requested' check (state in ('requested', 'accepted', 'running', 'finished', 'stopped', 'failed', 'refused')),
  why text,
  spent double precision not null default 0,              -- as the template reported it
  estimated boolean not null default false,
  requested_at timestamptz not null default now(),
  expires_at timestamptz not null,
  accepted_at timestamptz,
  running_at timestamptz,
  ended_at timestamptz,
  primary key (project_id, run_id),
  foreign key (project_id, command_id) references commands(project_id, id),
  foreign key (project_id, runner) references runners(project_id, name)
);
create index launches_runner on launches (project_id, runner, state);
create index launches_requested on launches (project_id, requested_at);

-- A key for one run, made for the process that a runner starts. Apart from api_keys, which the API itself cannot write.
create table run_keys (
  project_id uuid not null,
  run_id text not null,
  id uuid not null default gen_random_uuid(),
  org_id uuid not null references orgs(id),
  prefix text not null unique check (prefix like 'r%'),   -- those of api_keys are hex, so the two never meet
  hash bytea not null,
  created_at timestamptz not null default now(),
  expires_at timestamptz not null,
  ended_at timestamptz,
  primary key (project_id, run_id),
  foreign key (project_id, run_id) references launches(project_id, run_id)
);

do $$
declare t text;
begin
  foreach t in array array['runners', 'launches', 'run_keys'] loop
    execute format('alter table %I enable row level security', t);
    execute format('alter table %I force row level security', t);
    execute format($p$create policy tenant on %I using (org_id = nullif(current_setting('app.org_id', true), '')::uuid)
                    with check (org_id = nullif(current_setting('app.org_id', true), '')::uuid)$p$, t);
  end loop;
end $$;
grant select, insert, update on runners to swint_app;
grant select, insert, update (state, why, spent, estimated, accepted_at, running_at, ended_at) on launches to swint_app;
grant select (project_id, run_id, org_id, ended_at), insert, update (ended_at) on run_keys to swint_app;      -- never the hash

drop function swint_auth_key(text);
create function swint_auth_key(p text)
returns table (id uuid, org_id uuid, project_id uuid, hash bytea, scopes text[], run_id text)
language sql stable security definer set search_path = public as $$
  select id, org_id, project_id, hash, scopes, null from api_keys where prefix = p and revoked_at is null
  union all
  select id, org_id, project_id, hash, array['ingest', 'broker'], run_id from run_keys where prefix = p and ended_at is null and expires_at > now()
$$;
revoke all on function swint_auth_key(text) from public;
grant execute on function swint_auth_key(text) to swint_app;

-- Whether a key still works, and nothing else about it: a runner's name is free again once its key was revoked.
create function swint_key_works(k uuid) returns boolean
language sql stable security definer set search_path = public as $$
  select exists (select 1 from api_keys where id = k and revoked_at is null)
$$;
revoke all on function swint_key_works(uuid) from public;
grant execute on function swint_key_works(uuid) to swint_app;
