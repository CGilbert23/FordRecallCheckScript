-- Also tell Route Sheet when a key's Skipped button is turned on or off, so the car moves
-- to the Skipped Keys table on Route Sheet's Key Needed page (and back to Keys Needed when
-- it's turned off). Replaces the 2026-11-19 trigger, which only fired on Complete.
--
-- The body carries only the flag(s) that changed: { key_id, vin, status_done?, skipped? }.
-- Sending an unchanged status_done would make Route Sheet restamp the key's Completed date.
--
-- ORDER: deploy Route Sheet's key-status-webhook (which accepts `skipped`) and run its
-- add-key-skipped.sql migration FIRST. The old webhook rejects a body with no status_done.
--
-- BEFORE RUNNING: replace <KEY_STATUS_WEBHOOK_SECRET> with the value of Route Sheet's
-- KEY_STATUS_WEBHOOK_SECRET edge function secret (the same value the 2026-11-19 migration
-- used). Do not commit the real value.
-- Safe to re-run.

create extension if not exists pg_net;

create or replace function notify_route_sheet_key_status()
returns trigger
language plpgsql
security definer
set search_path = public, extensions, net
as $$
declare
  payload jsonb := jsonb_build_object('key_id', new.id, 'vin', new.vin);
begin
  if old.status_done is distinct from new.status_done then
    payload := payload || jsonb_build_object('status_done', new.status_done);
  end if;
  if old.skipped is distinct from new.skipped then
    payload := payload || jsonb_build_object('skipped', new.skipped);
  end if;

  perform net.http_post(
    url := 'https://qfiqqcrnskrpjzsowagf.supabase.co/functions/v1/key-status-webhook',
    body := payload,
    headers := jsonb_build_object(
      'Content-Type', 'application/json',
      'x-webhook-secret', '<KEY_STATUS_WEBHOOK_SECRET>'
    ),
    timeout_milliseconds := 10000
  );
  return new;
end;
$$;

drop trigger if exists mobile_keys_notify_route_sheet on mobile_keys;

create trigger mobile_keys_notify_route_sheet
  after update of status_done, skipped on mobile_keys
  for each row
  when (old.status_done is distinct from new.status_done
        or old.skipped is distinct from new.skipped)
  execute function notify_route_sheet_key_status();
