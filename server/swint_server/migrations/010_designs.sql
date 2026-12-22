-- A whole design from the console instead of a template on the runner's machine (docs/design-launch.md). Kept as the text whose hash was signed.
create table designs (
  project_id uuid not null references projects(id),
  sha256 text not null check (sha256 ~ '^[0-9a-f]{64}$'),
  org_id uuid not null references orgs(id),
  text text not null,
  created_at timestamptz not null default now(),
  primary key (project_id, sha256)
);
alter table designs enable row level security;
alter table designs force row level security;
create policy tenant on designs using (org_id = nullif(current_setting('app.org_id', true), '')::uuid)
  with check (org_id = nullif(current_setting('app.org_id', true), '')::uuid);
grant select, insert on designs to swint_app;

alter table launches add column design_sha256 text, alter column template drop not null, alter column template_sha256 drop not null,
  add foreign key (project_id, design_sha256) references designs(project_id, sha256),
  add constraint launches_of_one_kind check ((template is null) = (template_sha256 is null) and (template is null) = (design_sha256 is not null));
