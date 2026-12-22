-- Operator commands (docs/control-channel.md). The server stores the signed bytes and passes them on; it never signs.
create table control_keys (
  project_id uuid not null references projects(id),
  id text not null,                       -- first 16 hex digits of sha256(public key)
  org_id uuid not null references orgs(id),
  name text not null,
  public bytea not null check (octet_length(public) = 32),
  created_at timestamptz not null default now(),
  revoked_at timestamptz,
  primary key (project_id, id)
);

create table commands (
  project_id uuid not null references projects(id),
  id text not null,
  org_id uuid not null references orgs(id),
  seq bigint generated always as identity,
  run_id text not null,                   -- or * for every run in the project
  op text not null,
  key_id text not null,
  payload text not null,                  -- base64, exactly as signed
  sig text not null,
  expires_at timestamptz not null,
  received_at timestamptz not null default now(),
  primary key (project_id, id),
  foreign key (project_id, key_id) references control_keys(project_id, id)
);
create index commands_run_seq on commands (project_id, run_id, seq);

do $$
declare t text;
begin
  foreach t in array array['control_keys', 'commands'] loop
    execute format('alter table %I enable row level security', t);
    execute format('alter table %I force row level security', t);
    execute format($p$create policy tenant on %I using (org_id = nullif(current_setting('app.org_id', true), '')::uuid)
                    with check (org_id = nullif(current_setting('app.org_id', true), '')::uuid)$p$, t);
  end loop;
end $$;

grant select on control_keys to swint_app;
grant select, insert on commands to swint_app;
