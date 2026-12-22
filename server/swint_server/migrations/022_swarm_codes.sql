-- A swarm's address in the console: eight random characters that never change, also when it is renamed, so that no link
-- says what a swarm is or was called. Lowercase letters and digits without those that look alike (0 o 1 l i), as xxxx-xxxx.
-- They are no secret: who may see a swarm is decided as for its id.
create function swint_swarm_code() returns text
language plpgsql volatile as $$
declare
  chars constant text := '23456789abcdefghjkmnpqrstuvwxyz';
  b bytea := uuid_send(gen_random_uuid());
  out text := '';
begin
  for i in 0..7 loop
    out := out || substr(chars, 1 + get_byte(b, i) % 31, 1);
    if i = 3 then out := out || '-'; end if;
  end loop;
  return out;
end $$;

alter table swarms add column code text not null default swint_swarm_code()
  check (code ~ '^[2-9a-hjkmnp-z]{4}-[2-9a-hjkmnp-z]{4}$');
create unique index swarms_code on swarms (code);
