-- which agent started which, and the indexes the run pages read by
alter table agents add column parent_id text, add column task text, add column spawned_by text;

create index events_run_kind on events (project_id, run_id, kind, ts);
create index events_run_ts on events (project_id, run_id, ts);
