-- The role of the positions worker (workers/positions), which puts the agents of finished runs on the map.
-- In a project that is switched on, it may read what agents wrote (output, message) and positions, and add positions. Nothing else: no prompts in a
-- run's config, no keys, no tool calls or model calls, and it can't change or delete anything. Every project starts switched off.
alter table projects add column positions boolean not null default false;

do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'swint_positions') then
    create role swint_positions nologin;
  end if;
end $$;

grant usage on schema public to swint_positions;
grant select (id, positions) on projects to swint_positions;
grant select (project_id, id, org_id, swarm, status, mode, ended_at) on runs to swint_positions;
grant select (project_id, id, org_id, run_id, agent_id, seq, kind, payload, refs) on events to swint_positions;
grant insert (project_id, id, org_id, run_id, ts, kind, payload) on events to swint_positions;

-- The policy "tenant" holds for every role, and any role can set app.org_id. So each table has one policy that permits and one that restricts, with the
-- same rule: whatever the worker sets, it stays within the projects that are switched on.
do $$
declare
  on_ text := 'exists (select 1 from projects p where p.id = %I.project_id and p.positions)';
  reads text := $r$(kind in ('output', 'message') or (kind = 'observation' and payload->>'feature' in ('position', 'position-frame')))$r$;
  adds text := $w$kind = 'observation' and agent_id is null and payload->>'feature' in ('position', 'position-frame') and payload->>'by' = 'swint.positions'
    and exists (select 1 from runs r where r.project_id = events.project_id and r.id = events.run_id and r.org_id = events.org_id)$w$;
  how text;
begin
  foreach how in array array['permissive', 'restrictive'] loop
    execute format('create policy positions_%s on projects as %s for select to swint_positions using (positions)', how, how);
    execute format('create policy positions_%s on runs as %s for select to swint_positions using (' || format(on_, 'runs') || ')', how, how);
    execute format('create policy positions_read_%s on events as %s for select to swint_positions using (', how, how) || reads || ' and ' || format(on_, 'events') || ')';
    execute format('create policy positions_add_%s on events as %s for insert to swint_positions with check (', how, how) || adds || ' and ' || format(on_, 'events') || ')';
  end loop;
end $$;
