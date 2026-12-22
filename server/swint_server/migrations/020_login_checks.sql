-- `swint login`: the terminal learns from swint itself who confirmed, and one address can't take all the room for open requests.

-- Where a request came from: a number that only the running API can make from the address, never the address itself (net.py).
alter table connect_requests add column asked_from text;
create index connect_requests_from on connect_requests (asked_from) where asked_from is not null;

-- As before, and 'many' if this address has 20 that still wait. The new field may be left out, as an API does that is older than this.
drop function swint_connect_ask(text, text, bytea, text, text, text, text, uuid, text, uuid, text[]);
create function swint_connect_ask(v_code text, v_prefix text, v_hash bytea, v_name text, v_login text, v_client text, v_proof text,
                                  v_known uuid, v_known_by text, v_by_project uuid, v_runs text[], v_from text default null) returns text
language plpgsql security definer set search_path = public as $$
begin
  perform pg_advisory_xact_lock(7236406);
  delete from connect_requests where expires_at < now() - interval '1 hour';
  if (select count(*) from connect_requests where asked_from = v_from and state = 'waiting' and expires_at > now()) >= 20 then
    return 'many';
  end if;
  if (select count(*) from connect_requests where state = 'waiting' and expires_at > now()) >= 1000 then
    return 'full';
  end if;
  if exists (select 1 from machines where v_prefix in (prefix, before_prefix)) then
    return 'taken';
  end if;
  insert into connect_requests (code, prefix, hash, name, login, client, asked_proof, known, known_by, by_project, runs, asked_from)
    values (v_code, v_prefix, v_hash, v_name, v_login, v_client, v_proof, v_known, v_known_by, v_by_project, v_runs, v_from) on conflict do nothing;
  return case when found then null else 'taken' end;
end $$;

-- As before, and whose click it was and into which project: from the session that confirmed, never from what its page wrote.
drop function swint_connect_wait(text);
create function swint_connect_wait(v_prefix text)
returns table (hash bytea, state text, said text, proof text, account text, project_id uuid)
language sql stable security definer set search_path = public as $$
  select r.hash, r.state, r.said, r.proof, p.email, m.project_id
  from connect_requests r left join machines m on m.id = r.machine_id left join people p on p.id = m.person_id
  where r.prefix = v_prefix and r.expires_at > now()
$$;

revoke all on function swint_connect_ask(text, text, bytea, text, text, text, text, uuid, text, uuid, text[], text) from public;
revoke all on function swint_connect_wait(text) from public;
grant execute on function swint_connect_ask(text, text, bytea, text, text, text, text, uuid, text, uuid, text[], text) to swint_app;
grant execute on function swint_connect_wait(text) to swint_app;
