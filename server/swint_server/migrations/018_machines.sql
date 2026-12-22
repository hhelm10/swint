-- Machines that a person connected with `swint login` (PROTOCOL.md, section 1). What runs today goes on unchanged without them.
-- swint_app may touch none of these tables. It can only call the functions below, each of which does one thing.

create table machines (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null references orgs(id),
  project_id uuid not null references projects(id),
  person_id uuid not null references people(id),          -- who connected it. Its key ends when they go off the sign-in list
  name text not null,                                     -- both as the machine says: untrusted text
  login text not null,
  prefix text not null unique check (prefix like 'm%'),   -- api_keys have hex, run_keys an r and web_sessions an s, so they never meet
  hash bytea not null,
  -- The key that the terminal had when it asked for this one. It opens nothing, and still says which machine this is: the terminal may
  -- have died after the click and before it wrote the new key down.
  before_prefix text unique check (before_prefix like 'm%'),
  before_hash bytea,
  connected_at timestamptz not null default now(),
  removed_at timestamptz,
  removed_by uuid references people(id)                   -- null: it ended its own key
);
create index machines_project on machines (project_id);

-- whose a run is. Null: from a key made by hand, from a runner, or older than machines
alter table runs add column machine_id uuid references machines(id);
create index runs_machine on runs (machine_id) where machine_id is not null;

create table connect_requests (
  code text primary key,                                  -- it finds the request and opens nothing
  prefix text not null unique check (prefix like 'm%'),
  hash bytea not null,
  name text not null,
  login text not null,
  client text not null,
  asked_proof text not null,                              -- the terminal's, for the page. Nobody here can check it
  known uuid references machines(id),                     -- the machine whose earlier key came along,
  known_by text,                                          -- and the prefix of that key
  by_project uuid references projects(id),                -- the project of the key made by hand that came along,
  runs text[] not null default '{}',                      -- and the runs it had sent from this machine
  requested_at timestamptz not null default now(),
  expires_at timestamptz not null default now() + interval '5 minutes',
  state text not null default 'waiting' check (state in ('waiting', 'connected', 'cancelled')),
  machine_id uuid references machines(id),
  said text,                                              -- the page's word to the terminal, and its proof
  proof text
);

create table connect_misses (                             -- wrong codes, to slow down who guesses
  person_id uuid not null references people(id),
  at timestamptz not null default now()
);
create index connect_misses_person on connect_misses (person_id, at);

do $$
declare t text;
begin
  foreach t in array array['machines', 'connect_requests', 'connect_misses'] loop
    execute format('alter table %I enable row level security', t);      -- with no policy: nothing for anybody but the owner
    execute format('revoke all on %I from public', t);
  end loop;
end $$;

-- The key of a machine, also the one before it, and that of a machine that was removed: those still say which machine it is. Only a live one opens anything.
-- Apart from swint_auth_key, so that an older API doesn't take such a key for one without limits.
create function swint_machine_key(p text)
returns table (id uuid, org_id uuid, project_id uuid, hash bytea, live boolean)
language sql stable security definer set search_path = public as $$
  select m.id, m.org_id, m.project_id, case when m.prefix = p then m.hash else m.before_hash end,
         m.prefix = p and m.removed_at is null and exists (select 1 from may_sign_in s where s.person_id = m.person_id)
  from machines m where m.prefix = p or m.before_prefix = p
$$;

-- A terminal asks. Null if it may wait now, or why not.
create function swint_connect_ask(v_code text, v_prefix text, v_hash bytea, v_name text, v_login text, v_client text, v_proof text,
                                  v_known uuid, v_known_by text, v_by_project uuid, v_runs text[]) returns text
language plpgsql security definer set search_path = public as $$
begin
  perform pg_advisory_xact_lock(7236406);
  delete from connect_requests where expires_at < now() - interval '1 hour';
  if (select count(*) from connect_requests where state = 'waiting' and expires_at > now()) >= 1000 then
    return 'full';
  end if;
  if exists (select 1 from machines where v_prefix in (prefix, before_prefix)) then
    return 'taken';
  end if;
  insert into connect_requests (code, prefix, hash, name, login, client, asked_proof, known, known_by, by_project, runs)
    values (v_code, v_prefix, v_hash, v_name, v_login, v_client, v_proof, v_known, v_known_by, v_by_project, v_runs) on conflict do nothing;
  return case when found then null else 'taken' end;
end $$;

-- What became of it, for the terminal. The caller checks the hash.
create function swint_connect_wait(v_prefix text)
returns table (hash bytea, state text, said text, proof text)
language sql stable security definer set search_path = public as $$
  select r.hash, r.state, r.said, r.proof from connect_requests r where r.prefix = v_prefix and r.expires_at > now()
$$;

-- The live session of a person, for the functions that follow. `v_project`: which one, where the workspace has several. Only one of its own counts.
create function swint_connect_person(v_session uuid, v_project uuid)
returns table (person_id uuid, org_id uuid, project_id uuid, email text)
language sql stable security definer set search_path = public as $$
  select s.person_id, s.org_id, case when v_project is null then s.project_id else (select x.id from projects x where x.id = v_project and x.org_id = s.org_id) end, p.email from web_sessions s join people p on p.id = s.person_id
  where s.id = v_session and s.ended_at is null and s.expires_at > now()
    and exists (select 1 from may_sign_in m where m.person_id = s.person_id)
$$;

-- How a person's code stands: 'ok', 'no' for any code that doesn't wait, or 'slow' after ten wrong ones in ten minutes.
create function swint_connect_code(v_person uuid, v_code text) returns text
language plpgsql security definer set search_path = public as $$
begin
  perform pg_advisory_xact_lock(7236407, hashtext(v_person::text));      -- many at once count one after the other
  delete from connect_misses where at < now() - interval '10 minutes';
  if (select count(*) from connect_misses where person_id = v_person) >= 10 then
    return 'slow';
  end if;
  perform 1 from connect_requests where code = v_code and state = 'waiting' and expires_at > now() for update;
  if found then
    return 'ok';
  end if;
  insert into connect_misses (person_id) values (v_person);
  return 'no';
end $$;

-- The runs that a machine gets with the click, beside those it has: named by its terminal with a key that may write to them, in the
-- project of who confirms, and nobody's. A launched run is its runner's.
create function swint_connect_runs(v_code text, v_project uuid) returns setof text
language sql stable security definer set search_path = public as $$
  select u.id from connect_requests r join runs u on u.project_id = r.by_project and u.id = any (r.runs)
  where r.code = v_code and r.by_project = v_project and u.machine_id is null
    and not exists (select 1 from launches l where l.project_id = u.project_id and l.run_id = u.id)
$$;

create function swint_connect_look(v_session uuid, v_code text, v_project uuid)
returns table (found text, name text, login text, prefix text, hash bytea, proof text, asked float8,
               connected_at timestamptz, removed_at timestamptz, runs bigint)
language plpgsql security definer set search_path = public as $$
#variable_conflict use_column
declare
  me record;
  v_found text;
begin
  select * into me from swint_connect_person(v_session, v_project);
  v_found := case when me.person_id is null then 'no' else swint_connect_code(me.person_id, v_code) end;
  if v_found <> 'ok' then
    return query select v_found, null::text, null::text, null::text, null::bytea, null::text, null::float8, null::timestamptz, null::timestamptz, null::bigint;
    return;
  end if;
  return query
    select 'ok'::text, r.name, r.login, r.prefix, r.hash, r.asked_proof, date_part('epoch', now() - r.requested_at), m.connected_at, m.removed_at,
           case when m.id is not null then (select count(*) from runs u where u.machine_id = m.id)
                else (select count(*) from swint_connect_runs(v_code, me.project_id)) end
    from connect_requests r left join machines m on m.id = r.known and m.org_id = me.org_id and m.project_id = me.project_id
    where r.code = v_code;
end $$;

-- The click. All of it or nothing.
create function swint_connect_confirm(v_session uuid, v_code text, v_said text, v_proof text, v_project uuid)
returns table (found text, machine uuid)
language plpgsql security definer set search_path = public as $$
#variable_conflict use_column
declare
  me record;
  r connect_requests;
  v_found text;
  v_machine uuid;
  v_runs int;
begin
  select * into me from swint_connect_person(v_session, v_project);
  v_found := case when me.person_id is null then 'no' else swint_connect_code(me.person_id, v_code) end;
  if v_found = 'ok' and me.project_id is null then
    v_found := 'which';
  end if;
  if v_found <> 'ok' then
    return query select v_found, null::uuid;
    return;
  end if;
  select * into r from connect_requests where code = v_code;

  -- the key that came along is the one that the terminal surely has; if it is the older of the two, it stays
  update machines set before_prefix = case when before_prefix = r.known_by then before_prefix else prefix end,
                      before_hash = case when before_prefix = r.known_by then before_hash else hash end,
                      prefix = r.prefix, hash = r.hash, name = r.name, login = r.login, person_id = me.person_id,
                      connected_at = now(), removed_at = null, removed_by = null
    where id = r.known and org_id = me.org_id and project_id = me.project_id returning id into v_machine;
  if v_machine is null then
    insert into machines (org_id, project_id, person_id, name, login, prefix, hash)
      values (me.org_id, me.project_id, me.person_id, r.name, r.login, r.prefix, r.hash) returning id into v_machine;
  end if;
  update runs set machine_id = v_machine
    where project_id = me.project_id and machine_id is null and id in (select * from swint_connect_runs(v_code, me.project_id));
  get diagnostics v_runs = row_count;
  update connect_requests set state = 'connected', machine_id = v_machine, said = v_said, proof = v_proof,
                              expires_at = now() + interval '5 minutes' where code = v_code;
  insert into audit (org_id, project_id, actor, op, target)
    values (me.org_id, me.project_id, me.email, 'connect-machine', jsonb_build_object('machine', v_machine, 'runs', v_runs));
  return query select 'ok'::text, v_machine;
end $$;

create function swint_connect_cancel(v_session uuid, v_code text) returns text
language plpgsql security definer set search_path = public as $$
declare
  me record;
  v_found text;
begin
  select * into me from swint_connect_person(v_session, null);
  v_found := case when me.person_id is null then 'no' else swint_connect_code(me.person_id, v_code) end;
  if v_found = 'ok' then
    update connect_requests set state = 'cancelled' where code = v_code;
  end if;
  return v_found;
end $$;

create function swint_machines(v_session uuid)
returns table (id uuid, name text, login text, connected_at timestamptz, last_used_at timestamptz)
language sql stable security definer set search_path = public as $$
  select m.id, m.name, m.login, m.connected_at,
         (select max(greatest(r.last_heartbeat_at, r.last_event_at)) from runs r where r.machine_id = m.id)
  from swint_connect_person(v_session, null) me join machines m on m.org_id = me.org_id
  where m.removed_at is null order by m.connected_at desc
$$;

create function swint_remove_machine(v_session uuid, v_machine uuid) returns boolean
language sql security definer set search_path = public as $$
  with me as (select * from swint_connect_person(v_session, null)),
       x as (update machines m set removed_at = now(), removed_by = me.person_id from me
             where m.id = v_machine and m.org_id = me.org_id and m.removed_at is null returning m.org_id, m.project_id, m.id, me.email),
       l as (insert into audit (org_id, project_id, actor, op, target)
             select org_id, project_id, email, 'remove-machine', jsonb_build_object('machine', id) from x returning 1)
  select exists (select 1 from l)
$$;

-- by the machine's own key, which the API has checked
create function swint_end_machine(v_machine uuid) returns boolean
language sql security definer set search_path = public as $$
  with x as (update machines set removed_at = now() where id = v_machine and removed_at is null returning org_id, project_id, id),
       l as (insert into audit (org_id, project_id, actor, op, target)
             select org_id, project_id, 'machine', 'end-machine', jsonb_build_object('machine', id) from x returning 1)
  select exists (select 1 from l)
$$;

do $$
declare
  f text;
  inner_only text[] := array['swint_connect_person(uuid, uuid)', 'swint_connect_code(uuid, text)', 'swint_connect_runs(text, uuid)'];
begin
  foreach f in array inner_only || array['swint_machine_key(text)', 'swint_connect_ask(text, text, bytea, text, text, text, text, uuid, text, uuid, text[])',
      'swint_connect_wait(text)', 'swint_connect_look(uuid, text, uuid)', 'swint_connect_confirm(uuid, text, text, text, uuid)', 'swint_connect_cancel(uuid, text)',
      'swint_machines(uuid)', 'swint_remove_machine(uuid, uuid)', 'swint_end_machine(uuid)'] loop
    execute format('revoke all on function %s from public', f);
    if not f = any (inner_only) then
      execute format('grant execute on function %s to swint_app', f);
    end if;
  end loop;
end $$;
