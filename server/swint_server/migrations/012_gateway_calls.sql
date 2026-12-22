-- Model calls that a runner's gateway made and measured (docs/design-gateway.md). For a run that has a gateway these are the ones that count,
-- and what its program says about its calls is not added.
alter table launches add column measured boolean not null default false;
grant update (measured) on launches to swint_app;

create table gateway_calls (
  project_id uuid not null,
  run_id text not null,
  id text not null,
  org_id uuid not null references orgs(id),
  agent_id text,                                          -- as the program named it, if it did
  ts timestamptz not null,
  provider text not null,
  model text not null,
  input_tokens bigint not null,
  output_tokens bigint not null,
  cache_read_tokens bigint not null,
  cache_write_tokens bigint not null,
  cost_usd double precision not null,
  cost_source text not null check (cost_source in ('provider', 'estimate')),
  primary key (project_id, run_id, id),
  foreign key (project_id, run_id) references launches(project_id, run_id)
);
create index gateway_calls_ts on gateway_calls (project_id, ts);
alter table gateway_calls enable row level security;
alter table gateway_calls force row level security;
create policy tenant on gateway_calls using (org_id = nullif(current_setting('app.org_id', true), '')::uuid)
  with check (org_id = nullif(current_setting('app.org_id', true), '')::uuid);
grant select, insert on gateway_calls to swint_app;
