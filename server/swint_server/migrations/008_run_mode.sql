-- Whether a run's model calls were really made. Those of a dry run or a replay were not, so they are not spending.
alter table runs add column mode text not null default 'live' check (mode in ('live', 'dry-run', 'replay'));
alter table runs add column replay_of text;               -- the recording, or the run, that is replayed
create index runs_not_live on runs (project_id, id) where mode <> 'live';
