-- Who may sign in to a console, and whose workspace is whose. A workspace is an org: what keeps orgs apart keeps people apart.
-- swint_app may not touch any of these tables. It can only call the functions below, each of which does one thing.

create table people (
  id uuid primary key default gen_random_uuid(),
  google_sub text not null unique,                        -- Google's id of the account. Addresses can change or be given to somebody else
  email text not null,                                    -- as it was at the last sign-in
  created_at timestamptz not null default now(),
  signed_in_at timestamptz not null default now()
);

-- the sign-in list. An entry belongs to the first account that uses it; without one, nobody has yet
create table may_sign_in (
  email text primary key check (email = lower(btrim(email)) and email like '_%@_%'),
  person_id uuid unique references people(id),
  org_id uuid unique references orgs(id),                 -- the existing org that this person gets; null: a new one is made for them
  added_at timestamptz not null default now()
);

create table members (
  org_id uuid not null references orgs(id),
  person_id uuid not null references people(id),
  added_at timestamptz not null default now(),
  primary key (org_id, person_id),
  constraint one_workspace_each unique (person_id),       -- for now: one person, one workspace
  constraint one_person_each unique (org_id)              -- and the other way round. Several in one only needs this one dropped
);

-- a sign-in is also the key that reads and acts in one workspace until it ends
create table web_sessions (
  id uuid primary key default gen_random_uuid(),
  person_id uuid not null references people(id),
  org_id uuid not null references orgs(id),
  project_id uuid references projects(id),                -- null where the org has several: this key must then say which
  prefix text not null unique check (prefix like 's%'),   -- api_keys have hex and run_keys an r, so they never meet
  hash bytea not null,
  created_at timestamptz not null default now(),
  expires_at timestamptz not null,
  ended_at timestamptz
);
create index web_sessions_person on web_sessions (person_id);

create table used_sign_ins (                              -- each of Google's tokens works once. Kept only until that token has expired
  token_hash bytea primary key,
  expires_at timestamptz not null
);

create table people_log (                                 -- never a token, a key or a hash of one
  id bigint generated always as identity primary key,
  at timestamptz not null default now(),
  op text not null,
  email text,
  person_id uuid,
  org_id uuid,
  why text
);

do $$
declare t text;
begin
  foreach t in array array['people', 'may_sign_in', 'members', 'web_sessions', 'used_sign_ins', 'people_log'] loop
    execute format('alter table %I enable row level security', t);      -- with no policy: nothing for anybody but the owner
    execute format('revoke all on %I from public', t);
  end loop;
end $$;

-- One sign-in, whole or not at all. The caller has checked Google's token.
-- Says why not, or gives the workspace, which is made if this is the first time.
create function swint_sign_in(v_sub text, v_email text, v_token bytea, v_token_until timestamptz,
                              v_prefix text, v_hash bytea, v_life interval)
returns table (refused text, workspace uuid, project uuid, made boolean)
language plpgsql security definer set search_path = public as $$
#variable_conflict use_column
declare
  v_person uuid;
  v_had uuid;                                             -- the workspace they have already
  v_org uuid;
  v_project uuid;
  v_no text;                                              -- why not
  v_made boolean := false;
  e may_sign_in;                                          -- their entry on the list
begin
  perform pg_advisory_xact_lock(7236404);                 -- one at a time, so two at once cannot make two workspaces
  delete from used_sign_ins where expires_at < now();
  insert into used_sign_ins values (v_token, v_token_until) on conflict do nothing;
  if not found then
    v_no := 'used before';
  end if;

  select id into v_person from people where google_sub = v_sub;
  select m.* into e from may_sign_in m where m.person_id = v_person;
  if e.email is null then
    select m.* into e from may_sign_in m where m.email = v_email;
    if e.email is null then
      v_no := coalesce(v_no, 'not on the list');
    elsif e.person_id is not null then
      v_no := coalesce(v_no, 'the address belongs to another account');
    end if;
  end if;
  select org_id into v_had from members where person_id = v_person;
  if v_had is not null and e.org_id is not null and v_had <> e.org_id then
    v_no := coalesce(v_no, 'has another workspace already');
  end if;
  if v_no is not null then
    insert into people_log (op, email, person_id, why) values ('sign-in refused', v_email, v_person, v_no);
    return query select v_no, null::uuid, null::uuid, false;
    return;
  end if;

  if v_person is null then
    insert into people (google_sub, email) values (v_sub, v_email) returning id into v_person;
  else
    update people set email = v_email, signed_in_at = now() where id = v_person;
  end if;
  update may_sign_in set person_id = v_person where email = e.email;
  v_org := v_had;
  if v_org is null then
    v_org := e.org_id;
    if v_org is null then
      insert into orgs (name) values ('workspace-' || v_person) returning id into v_org;
      insert into projects (org_id, name) values (v_org, 'main');
      v_made := true;
    end if;
    insert into members (org_id, person_id) values (v_org, v_person);
    insert into people_log (op, email, person_id, org_id)
      values (case when v_made then 'workspace created' else 'given an existing workspace' end, v_email, v_person, v_org);
  end if;
  select case when count(*) = 1 then (array_agg(id))[1] end into v_project from projects where org_id = v_org;
  delete from web_sessions where expires_at < now() - interval '7 days';
  insert into web_sessions (person_id, org_id, project_id, prefix, hash, expires_at)
    values (v_person, v_org, v_project, v_prefix, v_hash, now() + v_life);
  insert into people_log (op, email, person_id, org_id) values ('signed in', v_email, v_person, v_org);
  return query select null::text, v_org, v_project, v_made;
end $$;

-- What a session is, for whoever holds its key. Nothing once it has ended or the person is off the list.
create function swint_session(s uuid)
returns table (email text, workspace uuid, project uuid, age float8, left_for float8)
language sql stable security definer set search_path = public as $$
  select p.email, s.org_id, s.project_id,
         date_part('epoch', now() - s.created_at), date_part('epoch', s.expires_at - now())
  from web_sessions s join people p on p.id = s.person_id
  where s.id = $1 and s.ended_at is null and s.expires_at > now()
    and exists (select 1 from may_sign_in m where m.person_id = s.person_id)
$$;

create function swint_end_session(s uuid) returns boolean
language sql security definer set search_path = public as $$
  with x as (update web_sessions set ended_at = now() where id = s and ended_at is null returning person_id, org_id),
       l as (insert into people_log (op, email, person_id, org_id)
             select 'signed out', p.email, p.id, x.org_id from x join people p on p.id = x.person_id returning 1)
  select exists (select 1 from l)
$$;

-- The first control key of a workspace's project, put there by the console that signs with it.
-- Gives the one that is there; a second one is for the admin CLI.
create function swint_first_control_key(v_org uuid, v_project uuid, v_id text, v_public bytea) returns text
language plpgsql security definer set search_path = public as $$
declare v_there text;
begin
  perform pg_advisory_xact_lock(7236405, hashtext(v_project::text));
  select id into v_there from control_keys where project_id = v_project and org_id = v_org
    order by (id = v_id and revoked_at is null) desc, created_at limit 1;
  if v_there is null then
    insert into control_keys (project_id, id, org_id, name, public)
      values (v_project, v_id, v_org, 'console', v_public);
    insert into audit (org_id, project_id, actor, op, target)
      values (v_org, v_project, 'console', 'add-control-key', jsonb_build_object('id', v_id));
    v_there := v_id;
  end if;
  return v_there;
end $$;

create or replace function swint_auth_key(p text)
returns table (id uuid, org_id uuid, project_id uuid, hash bytea, scopes text[], run_id text)
language sql stable security definer set search_path = public as $$
  select id, org_id, project_id, hash, scopes, null from api_keys where prefix = p and revoked_at is null
  union all
  select id, org_id, project_id, hash, array['ingest', 'broker'], run_id from run_keys
  where prefix = p and ended_at is null and expires_at > now()
  union all
  select s.id, s.org_id, s.project_id, s.hash, array['read', 'operate', 'control', 'session'], null from web_sessions s
  where s.prefix = p and s.ended_at is null and s.expires_at > now()
    and exists (select 1 from may_sign_in m where m.person_id = s.person_id)
$$;

do $$
declare f text;
begin
  foreach f in array array['swint_sign_in(text, text, bytea, timestamptz, text, bytea, interval)', 'swint_session(uuid)',
                           'swint_end_session(uuid)', 'swint_first_control_key(uuid, uuid, text, bytea)'] loop
    execute format('revoke all on function %s from public', f);
    execute format('grant execute on function %s to swint_app', f);
  end loop;
end $$;
