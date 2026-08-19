-- Kedge ML-001 §7.4 — prediction log. The company's track record, the audit
-- trail for Certified, and free future training data. Append-only; ships
-- before the first score does.

create table if not exists predictions (
    id                    bigint generated always as identity primary key,
    brokerage_id          uuid not null,
    file_id               text not null,
    ts                    timestamptz not null default now(),
    model_version         text not null,
    feature_snapshot_hash text not null,
    output_distribution   jsonb not null
);

create index if not exists idx_pred_file on predictions (file_id, ts);

create or replace function predictions_immutable() returns trigger as $$
begin
    raise exception 'prediction log is append-only';
end;
$$ language plpgsql;

drop trigger if exists predictions_no_update on predictions;
create trigger predictions_no_update before update on predictions
    for each row execute function predictions_immutable();

drop trigger if exists predictions_no_delete on predictions;
create trigger predictions_no_delete before delete on predictions
    for each row execute function predictions_immutable();

alter table predictions enable row level security;

create policy predictions_select on predictions for select
    using (brokerage_id = (auth.jwt() ->> 'brokerage_id')::uuid);

-- inserts come only from the scoring service role
create policy predictions_insert on predictions for insert
    with check (auth.role() = 'service_role');
