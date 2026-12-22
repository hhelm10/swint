-- How each call's answer ended and what went into reasoning, where the provider says so (docs/design-gateway.md).
alter table gateway_calls add column finish_reason text;
alter table gateway_calls add column reasoning_tokens bigint;
