-- Sessions and assets are deleted some days after anything last arrived for them (docs/design-deletion.md). Switched off until an admin says so.
-- swint_app can't delete anything of its choosing: it calls swint_delete_inactive(), which decides by itself what is due.

-- When something last arrived for a run, by the server's clock. The time of its last event says less: an import is old on the day it comes.
alter table runs add column arrived_at timestamptz not null default now(),
                 add column deleting boolean not null default false;
update runs r set arrived_at = greatest(r.last_heartbeat_at, least(r.started_at, now()),
  (select e.received_at from events e where e.project_id = r.project_id and e.run_id = r.id order by e.seq desc limit 1));

-- Days to keep. Null: the next one counts, which is the workspace's and then 14. 0: never delete.
alter table orgs add column keep_days int check (keep_days >= 0);
alter table swarms add column keep_days int check (keep_days >= 0);
revoke insert, update on swarms from swint_app;           -- the API may name a swarm, and not say how long it is kept
grant insert (project_id, id, org_id, name), update (name) on swarms to swint_app;

create table deletion (                                   -- one row: since when it is switched on, or null
  one boolean primary key default true check (one),
  on_since timestamptz
);
insert into deletion default values;

-- What is left of a deleted run: that it was there, and whose it was, so that no other machine gets its id.
create table deleted_runs (
  project_id uuid not null references projects(id),
  id text not null,
  org_id uuid not null references orgs(id),
  machine_id uuid references machines(id),
  deleted_at timestamptz not null default now(),
  done_at timestamptz,                                    -- null: some of it is still there
  primary key (project_id, id)
);
create index deleted_runs_open on deleted_runs (deleted_at) where done_at is null;

alter table deletion enable row level security;           -- with no policy: nothing for anybody but the owner
alter table deleted_runs enable row level security;
revoke all on deletion, deleted_runs from public;

-- A run that is being deleted is gone for every reader at once, however long the rest of it takes.
create policy not_deleting on runs as restrictive to swint_app using (not deleting) with check (true);

-- Each run with the time from which it may be deleted. Runs of one `unit` go together or not at all: those of an asset's swarm, and
-- otherwise a run with the monitor that watches it.
create view run_ages as
with kinds as (
  select r.project_id, r.org_id, r.id, r.name, r.swarm, r.machine_id, r.arrived_at,
         bool_or(coalesce(r.config->>'kind' = 'asset', false)) over (partition by r.project_id, r.swarm) and r.swarm is not null
           or coalesce(r.config->>'kind' = 'asset', false) as asset,
         case when r.config->>'kind' = 'monitor' then r.config->>'watches' end as watches,
         coalesce(s.keep_days, o.keep_days, 14) as days,
         exists (select 1 from launches l where l.project_id = r.project_id and l.run_id = r.id and l.state in ('requested', 'accepted', 'running')) as open
  from runs r join orgs o on o.id = r.org_id left join swarms s on s.project_id = r.project_id and s.id = r.swarm
), units as (
  select *, case when asset and swarm is not null then 'swarm ' || swarm else 'run ' || coalesce(watches, id) end as unit from kinds
)
select project_id, org_id, id, name, swarm, machine_id, asset, unit, arrived_at,
       case when bool_or(open or days = 0) over u then null
            else max(arrived_at) over u + make_interval(days => max(days) over u) end as due
from units window u as (partition by project_id, unit);
revoke all on run_ages from public;

-- One small step of it, in a transaction of its own: 'more' until nothing is due, then 'idle'. 'busy': another process is at it.
create function swint_delete_inactive(v_rows int) returns text
language plpgsql security definer set search_path = public as $$
declare
  u record;
  d deleted_runs;
  t text;
  n int;
  v_swarm text;
  v_design text;
  v_links text[];
  v_commands text[];
begin
  if not exists (select 1 from deletion where on_since is not null) then
    return 'off';
  end if;
  if not pg_try_advisory_xact_lock(7236408) then
    return 'busy';
  end if;

  select * into d from deleted_runs where done_at is null order by deleted_at, id limit 1;
  if not found then                                       -- nothing is half done, so mark the next ones
    select project_id, unit into u from run_ages where due < now() order by due limit 1;
    if not found then
      return 'idle';
    end if;
    perform 1 from runs r where r.project_id = u.project_id
      and r.id in (select a.id from run_ages a where a.project_id = u.project_id and a.unit = u.unit) order by r.id for update;
    -- nothing can arrive now, so look again
    insert into deleted_runs (project_id, id, org_id, machine_id)
      select a.project_id, a.id, a.org_id, a.machine_id from run_ages a where a.project_id = u.project_id and a.unit = u.unit and a.due < now();
    update runs r set deleting = true from deleted_runs x
      where x.done_at is null and r.project_id = x.project_id and r.id = x.id;
    insert into audit (org_id, project_id, actor, op, target)
      select x.org_id, x.project_id, 'swint', 'delete-run', jsonb_build_object('run', x.id) from deleted_runs x where x.done_at is null;
    return 'more';
  end if;

  select swarm into v_swarm from runs where project_id = d.project_id and id = d.id;
  perform 1 from swarms where project_id = d.project_id and id = v_swarm for update;       -- in the order in which the API takes them
  perform 1 from runs where project_id = d.project_id and id = d.id for update;

  foreach t in array array['events', 'gateway_calls', 'edges', 'exact_edges', 'agents'] loop
    execute format('delete from %I where ctid = any (array(select ctid from %I where project_id = $1 and run_id = $2 limit $3))', t, t)
      using d.project_id, d.id, v_rows;
    get diagnostics n = row_count;
    if n = v_rows then
      return 'more';
    end if;
  end loop;

  select array_agg(id), array_agg(a_command) || array_agg(b_command) into v_links, v_commands
    from connections where project_id = d.project_id and d.id in (a_run, b_run);
  delete from agent_messages where ctid = any (array(
    select ctid from agent_messages where project_id = d.project_id and connection = any (v_links) limit v_rows));
  get diagnostics n = row_count;
  if n = v_rows then
    return 'more';
  end if;

  delete from connections where project_id = d.project_id and id = any (v_links);
  delete from run_keys where project_id = d.project_id and run_id = d.id;
  delete from launches where project_id = d.project_id and run_id = d.id returning design_sha256 into v_design;
  delete from designs x where x.project_id = d.project_id and x.sha256 = v_design
    and not exists (select 1 from launches l where l.project_id = d.project_id and l.design_sha256 = v_design);
  delete from commands where project_id = d.project_id and (run_id = d.id or id = any (v_commands));
  update runs set replay_of = null where project_id = d.project_id and replay_of = d.id;
  delete from runs where project_id = d.project_id and id = d.id;
  delete from swarms s where s.project_id = d.project_id and s.id = v_swarm
    and not exists (select 1 from runs r where r.project_id = d.project_id and r.swarm = v_swarm);
  update deleted_runs set done_at = now() where project_id = d.project_id and id = d.id;
  return 'more';
end $$;

-- Asked with every batch, after its run was written. Null: go on. 'other': it was another machine's. 'deleted': only the whole session brings it
-- back, which `v_again` says this is, and then it belongs to the machine it belonged to before.
create function swint_run_again(v_project uuid, v_run text, v_machine uuid, v_again boolean) returns text
language plpgsql security definer set search_path = public as $$
declare
  d deleted_runs;
begin
  select * into d from deleted_runs where project_id = v_project and id = v_run
    and org_id = nullif(current_setting('app.org_id', true), '')::uuid for update;
  if not found then
    return null;
  end if;
  if v_machine <> d.machine_id then
    return 'other';
  end if;
  if d.done_at is null or not v_again then
    return 'deleted';
  end if;
  delete from deleted_runs where project_id = v_project and id = v_run;
  update runs set machine_id = coalesce(d.machine_id, v_machine) where project_id = v_project and id = v_run;
  return null;
end $$;

revoke all on function swint_delete_inactive(int), swint_run_again(uuid, text, uuid, boolean) from public;
grant execute on function swint_delete_inactive(int), swint_run_again(uuid, text, uuid, boolean) to swint_app;
