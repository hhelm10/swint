-- when the run's watcher last said it was there, by the server's clock; null for a run that never had one
alter table runs add column last_heartbeat_at timestamptz;
