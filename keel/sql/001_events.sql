-- Kedge ML-001 §10.1 — events table (Supabase/Postgres, Kedge org)
-- Append-only, RLS by brokerage. State is always a derivation.

create table if not exists events (
    event_id        text primary key,          -- ulid: sortable, unique
    brokerage_id    uuid not null,
    file_id         text not null,
    ts              timestamptz not null,      -- when it happened in the world
    recorded_at     timestamptz not null default now(),  -- when Keel learned of it
    type            text not null,             -- dot-namespaced taxonomy (§3.2)
    actor           jsonb not null,            -- {role, id}
    payload         jsonb not null default '{}',
    source          text not null check (source in
                      ('manual','email_ingest','boldtrail','mls','doc_extract','api')),
    confidence      real not null default 1.0 check (confidence between 0 and 1),
    schema_version  int  not null default 1,
    constraint recorded_after_ts check (recorded_at >= ts)
);

create index if not exists idx_events_file on events (file_id, recorded_at);
create index if not exists idx_events_brokerage on events (brokerage_id, recorded_at);

-- Append-only: no update, no delete, for anyone including table owner paths
-- that go through the API. (Superuser DDL can still fix true disasters.)
create or replace function events_immutable() returns trigger as $$
begin
    raise exception 'events log is append-only';
end;
$$ language plpgsql;

drop trigger if exists events_no_update on events;
create trigger events_no_update before update on events
    for each row execute function events_immutable();

drop trigger if exists events_no_delete on events;
create trigger events_no_delete before delete on events
    for each row execute function events_immutable();

-- RLS by brokerage (§10.1)
alter table events enable row level security;

create policy events_select on events for select
    using (brokerage_id = (auth.jwt() ->> 'brokerage_id')::uuid);

create policy events_insert on events for insert
    with check (brokerage_id = (auth.jwt() ->> 'brokerage_id')::uuid);
