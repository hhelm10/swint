-- Messages from the operator to agents of a launched run, also in the name of another agent (docs/design-messages.md).
alter table launches add column takes text[] not null default '{}';      -- what its program says it takes
grant update (takes) on launches to swint_app;

-- An edge that a person made, by the command they signed. Nothing else may set it, and each command makes one at most.
alter table exact_edges add column command text, add foreign key (project_id, command) references commands(project_id, id),
  add constraint exact_edges_command_kind check (command is null or (kind = 'messages' and refused is null));
create unique index exact_edges_command on exact_edges (project_id, command) where command is not null;
