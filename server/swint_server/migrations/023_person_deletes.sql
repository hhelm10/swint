-- A person deletes a session, or a swarm with its sessions, in the console (docs/deletion.md). It goes the way automatic deletion
-- takes a run: hidden from every reader at once, then removed in small steps by swint_delete_inactive(), which now finishes what a
-- person started also while automatic deletion is off.

-- by_person: the watch that streamed it then (watch_id) is over, and gets no more of it. A new watch of the session, which the person
-- starts, sends it again from its beginning, as after automatic deletion.
alter table deleted_runs add column by_person boolean not null default false,
                         add column watch_id text;

-- Marks the runs of the caller's own org that are named, and returns their ids. swint_app can't delete what it likes: only runs of
-- the org of this transaction, that are not being deleted already. Whether a launched run still runs is checked by the API first.
create function swint_delete_runs(v_project uuid, v_runs text[], v_by text) returns text[]
language plpgsql security definer set search_path = public as $$
declare
  v_org uuid := nullif(current_setting('app.org_id', true), '')::uuid;
  v_done text[];
begin
  if v_org is null then
    return '{}';
  end if;
  perform 1 from swarms s where s.project_id = v_project and s.org_id = v_org
    and s.id in (select r.swarm from runs r where r.project_id = v_project and r.id = any (v_runs)) order by s.id for update;
  perform 1 from runs r where r.project_id = v_project and r.org_id = v_org and r.id = any (v_runs) order by r.id for update;
  with marked as (
    insert into deleted_runs (project_id, id, org_id, machine_id, by_person, watch_id)
      select r.project_id, r.id, r.org_id, r.machine_id, true, r.watch_id from runs r
        where r.project_id = v_project and r.org_id = v_org and r.id = any (v_runs) and not r.deleting
      on conflict (project_id, id) do update set by_person = true, watch_id = excluded.watch_id, deleted_at = now(),
        done_at = null, machine_id = coalesce(deleted_runs.machine_id, excluded.machine_id)
      returning id
  )
  select coalesce(array_agg(id order by id), '{}') into v_done from marked;
  update runs set deleting = true where project_id = v_project and id = any (v_done);
  insert into audit (org_id, project_id, actor, op, target, detail)
    select v_org, v_project, v_by, 'delete-run', jsonb_build_object('run', x), '{"by": "person"}'::jsonb from unnest(v_done) x;
  return v_done;
end $$;

create or replace function swint_delete_inactive(v_rows int) returns text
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
  if not exists (select 1 from deletion where on_since is not null)
     and not exists (select 1 from deleted_runs where done_at is null and by_person) then
    return 'off';
  end if;
  if not pg_try_advisory_xact_lock(7236408) then
    return 'busy';
  end if;

  select * into d from deleted_runs where done_at is null order by deleted_at, id limit 1;
  if not found then                                       -- nothing is half done, so mark the next ones
    if not exists (select 1 from deletion where on_since is not null) then
      return 'off';
    end if;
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

-- Asked with every batch, before anything is written: whether a person deleted this run while this very watch streamed it.
create function swint_run_deleted(v_project uuid, v_run text, v_watch text) returns boolean
language sql stable security definer set search_path = public as $$
  select exists (select 1 from deleted_runs where project_id = v_project and id = v_run and by_person and v_watch is not null
    and watch_id = v_watch and org_id = nullif(current_setting('app.org_id', true), '')::uuid)
$$;

-- A swarm with no session in it, as moves can leave one, or an asset's before anything arrived: the row alone goes. False where
-- it is not this org's, or where a session is in it after all (one that arrives meanwhile waits for the lock, and is seen).
create function swint_delete_empty_swarm(v_project uuid, v_swarm text, v_by text) returns boolean
language plpgsql security definer set search_path = public as $$
declare
  v_org uuid := nullif(current_setting('app.org_id', true), '')::uuid;
begin
  if v_org is null then
    return false;
  end if;
  perform 1 from swarms where project_id = v_project and org_id = v_org and id = v_swarm for update;
  if not found or exists (select 1 from runs where project_id = v_project and swarm = v_swarm) then
    return false;
  end if;
  delete from swarms where project_id = v_project and id = v_swarm;
  insert into audit (org_id, project_id, actor, op, target, detail)
    values (v_org, v_project, v_by, 'delete-swarm', jsonb_build_object('swarm', v_swarm), '{"by": "person"}'::jsonb);
  return true;
end $$;

revoke all on function swint_delete_runs(uuid, text[], text), swint_run_deleted(uuid, text, text),
  swint_delete_empty_swarm(uuid, text, text) from public;
grant execute on function swint_delete_runs(uuid, text[], text), swint_run_deleted(uuid, text, text),
  swint_delete_empty_swarm(uuid, text, text) to swint_app;
