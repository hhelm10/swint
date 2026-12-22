-- Two watched sessions that a person connected, so that they can write to each other (docs/design-connect.md). The server stores and passes on what was
-- signed; the watches check it again and trust nothing it says.
alter table runs add column watch_key text;               -- the public key of the watch beside it, made anew at each start

create table connections (
  project_id uuid not null references projects(id),
  id text not null,
  org_id uuid not null references orgs(id),
  a_run text not null,
  b_run text not null check (b_run <> a_run),
  a_name text not null,
  b_name text not null,
  a_key text not null,
  b_key text not null,
  both_ways boolean not null,                             -- otherwise only from a to b
  a_command text not null,
  b_command text not null,
  by text not null,
  created_at timestamptz not null default now(),
  expires_at timestamptz not null,
  ended_at timestamptz,
  ended_by text,
  a_said text,                                            -- what each watch made of its command, from its receipt
  b_said text,
  a_refused int not null default 0,                       -- messages of a that were not let through: why, and when the last
  a_refused_why text,
  a_refused_at timestamptz,
  b_refused int not null default 0,
  b_refused_why text,
  b_refused_at timestamptz,
  primary key (project_id, id),
  foreign key (project_id, a_run) references runs(project_id, id),
  foreign key (project_id, b_run) references runs(project_id, id),
  foreign key (project_id, a_command) references commands(project_id, id),
  foreign key (project_id, b_command) references commands(project_id, id)
);
create index connections_a on connections (project_id, a_run);
create index connections_b on connections (project_id, b_run);

create table agent_messages (
  project_id uuid not null,
  id text not null,
  org_id uuid not null references orgs(id),
  seq bigint generated always as identity,
  connection text not null,
  from_run text not null,
  to_run text not null,
  payload text not null,                                  -- base64, exactly as the sender's watch signed it
  sigs jsonb not null,
  received_at timestamptz not null default now(),
  expires_at timestamptz not null,
  status text check (status in ('taken', 'delivered', 'undelivered', 'rejected')),       -- as the recipient's watch says
  reason text,
  receipt text,                                           -- the event that says so
  primary key (project_id, id),
  foreign key (project_id, connection) references connections(project_id, id)
);
create index agent_messages_to on agent_messages (project_id, to_run, seq);
create index agent_messages_from on agent_messages (project_id, from_run, to_run, received_at);

do $$
declare t text;
begin
  foreach t in array array['connections', 'agent_messages'] loop
    execute format('alter table %I enable row level security', t);
    execute format('alter table %I force row level security', t);
    execute format($p$create policy tenant on %I using (org_id = nullif(current_setting('app.org_id', true), '')::uuid)
                    with check (org_id = nullif(current_setting('app.org_id', true), '')::uuid)$p$, t);
  end loop;
end $$;

-- Who is connected, with which keys and until when, and what was written, can never be changed.
grant select, insert on connections, agent_messages to swint_app;
grant update (ended_at, ended_by, a_said, b_said, a_refused, a_refused_why, a_refused_at, b_refused, b_refused_why, b_refused_at) on connections to swint_app;
grant update (status, reason, receipt) on agent_messages to swint_app;
