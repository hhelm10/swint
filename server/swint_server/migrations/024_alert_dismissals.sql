-- A person dismisses a group of alerts in the console: for them alone, up to the newest alert of the group they saw. A later one
-- opens the group again. Nobody else's view, no decision and no event of the run changes (docs/swarms.md, "Alert groups").

create table alert_dismissals (
  org_id uuid not null references orgs(id),
  project_id uuid not null references projects(id),
  person_id uuid not null references people(id) on delete cascade,
  run_id text not null,
  group_key text not null check (group_key ~ '^g[0-9a-f]{20}$'),
  through_seq bigint not null check (through_seq >= 0),   -- the newest alert of the group they saw; later ones open it again
  dismissed_at timestamptz not null default now(),
  primary key (project_id, person_id, run_id, group_key),
  foreign key (project_id, run_id) references runs(project_id, id) on delete cascade
);
create index alert_dismissals_person on alert_dismissals (person_id);

alter table alert_dismissals enable row level security;
alter table alert_dismissals force row level security;
create policy tenant on alert_dismissals using (org_id = nullif(current_setting('app.org_id', true), '')::uuid)
  with check (org_id = nullif(current_setting('app.org_id', true), '')::uuid);
revoke all on alert_dismissals from public;
grant select on alert_dismissals to swint_app;              -- written only by the functions below

-- the alerts of a project by when swint received them, and the decisions on each, for the counts of the last 7 days
create index events_alerts on events (project_id, received_at) where kind = 'annotation' and payload->>'type' = 'alert';
create index events_decisions on events (project_id, run_id, parent_id)
  where kind = 'annotation' and payload->>'type' = 'decision' and parent_id is not null;

-- The person of a session that has not ended, in the org of this transaction. Null for any other key, or another org's session.
create function swint_person(v_session uuid) returns uuid
language sql stable security definer set search_path = public as $$
  select s.person_id from web_sessions s
    where s.id = v_session and s.ended_at is null and s.expires_at > now()
      and s.org_id = nullif(current_setting('app.org_id', true), '')::uuid
$$;

-- Dismisses the group v_group of the session's person up to the alert v_seq of v_run, which must be an alert of a run of this org
-- and project. Returns the stored watermark, which never goes back; null if nothing was written. The API works out the group.
create function swint_dismiss(v_session uuid, v_project uuid, v_run text, v_group text, v_seq bigint) returns bigint
language plpgsql security definer set search_path = public as $$
declare
  v_org uuid := nullif(current_setting('app.org_id', true), '')::uuid;
  v_person uuid := swint_person(v_session);
  v_through bigint;
begin
  if v_org is null or v_person is null then
    return null;
  end if;
  perform 1 from events e join runs r on r.project_id = e.project_id and r.id = e.run_id
    where e.project_id = v_project and e.run_id = v_run and e.seq = v_seq and e.org_id = v_org and r.org_id = v_org
      and not r.deleting and e.kind = 'annotation' and e.payload->>'type' = 'alert';
  if not found then
    return null;
  end if;
  insert into alert_dismissals (org_id, project_id, person_id, run_id, group_key, through_seq)
    values (v_org, v_project, v_person, v_run, v_group, v_seq)
    on conflict (project_id, person_id, run_id, group_key) do update
      set through_seq = greatest(alert_dismissals.through_seq, excluded.through_seq), dismissed_at = now()
    returning through_seq into v_through;
  return v_through;
end $$;

-- Undoes that person's dismissal, only if it still stands at v_through: a page that is behind cannot undo a newer one.
-- 'undone', 'changed' (it stands at another watermark now) or 'none'.
create function swint_undismiss(v_session uuid, v_project uuid, v_run text, v_group text, v_through bigint) returns text
language plpgsql security definer set search_path = public as $$
declare
  v_org uuid := nullif(current_setting('app.org_id', true), '')::uuid;
  v_person uuid := swint_person(v_session);
begin
  if v_org is null or v_person is null then
    return 'none';
  end if;
  delete from alert_dismissals where org_id = v_org and project_id = v_project and person_id = v_person and run_id = v_run
    and group_key = v_group and through_seq = v_through;
  if found then
    return 'undone';
  end if;
  perform 1 from alert_dismissals where org_id = v_org and project_id = v_project and person_id = v_person and run_id = v_run
    and group_key = v_group;
  return case when found then 'changed' else 'none' end;
end $$;

revoke all on function swint_person(uuid), swint_dismiss(uuid, uuid, text, text, bigint),
  swint_undismiss(uuid, uuid, text, text, bigint) from public;
grant execute on function swint_person(uuid), swint_dismiss(uuid, uuid, text, text, bigint),
  swint_undismiss(uuid, uuid, text, text, bigint) to swint_app;
