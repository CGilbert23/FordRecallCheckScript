-- Supabase base schema for Fred Beans Mobile Service.
-- Run this in the Supabase SQL Editor when setting up a NEW project.
-- For an existing project, the tables below already exist — run any files in
-- this directory named `<date>_*.sql` instead, in chronological order.

-- Schedules: one row per recurring recall check
create table schedules (
  id uuid primary key default gen_random_uuid(),
  company_name text not null,
  location text not null check (location in (
    'Boyertown', 'Doylestown', 'Exton', 'Langhorne', 'Newtown',
    'Washington', 'West Chester', 'Mechanicsburg', 'Company-Wide'
  )),
  cadence text not null check (cadence in ('daily', 'monthly', 'quarterly')),
  vins text not null,
  vin_units jsonb,
  recipients text[] not null default '{}',
  active boolean not null default true,
  account_id uuid,  -- FK constraint added after `accounts` is created below
  -- First fire for monthly/quarterly schedules. The scheduler uses this as the
  -- start_date of an IntervalTrigger (every 30 or 90 days). NULL = legacy
  -- behavior (fire on the 1st of the month via a cron trigger).
  anchor_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

-- Run log: one row per execution (scheduled or manual)
create table schedule_runs (
  id uuid primary key default gen_random_uuid(),
  schedule_id uuid not null references schedules(id) on delete cascade,
  started_at timestamptz not null default now(),
  finished_at timestamptz,
  vin_count integer not null default 0,
  recalls_found integer,
  email_sent boolean not null default false,
  error text,
  triggered_by text not null default 'scheduled' check (triggered_by in ('scheduled', 'manual'))
);

create index schedule_runs_schedule_id_idx on schedule_runs(schedule_id);
create index schedule_runs_started_at_idx on schedule_runs(started_at desc);

-- One-time recall runs: persists the run log for ad-hoc /submit jobs so it
-- survives container restarts. The in-memory `jobs` dict in app.py is still
-- used for live progress polling; the run-log page reads from this table.
create table one_time_runs (
  id uuid primary key default gen_random_uuid(),
  job_id text not null,
  started_at timestamptz not null default now(),
  finished_at timestamptz,
  status text not null default 'queued' check (status in (
    'queued', 'starting', 'running', 'complete', 'error'
  )),
  vin_count integer not null default 0,
  vins text[] not null default '{}',
  recalls_found integer,
  customer_name text,
  output_file text,
  email text,
  email_sent boolean,
  error text
);

create index one_time_runs_started_at_idx on one_time_runs(started_at desc);
create index one_time_runs_job_id_idx on one_time_runs(job_id);

-- Keep updated_at fresh on edits
create or replace function set_updated_at()
returns trigger as $$
begin
  new.updated_at = now();
  return new;
end;
$$ language plpgsql;

create trigger schedules_updated_at
  before update on schedules
  for each row execute function set_updated_at();

-- Accounts: master record for an existing customer.
create table accounts (
  id uuid primary key default gen_random_uuid(),
  company_name text not null,
  market text not null check (market in (
    'Boyertown', 'Doylestown', 'Exton', 'Langhorne', 'Newtown',
    'Washington', 'West Chester', 'Mechanicsburg', 'Company-Wide'
  )),
  account_rep text not null,
  fleet_manager text,
  fleet_manager_email text,
  fleet_manager_phone text,
  fleet_manager_2 text,
  fleet_manager_2_email text,
  fleet_manager_2_phone text,
  service_type text not null check (service_type in ('Full Service', 'Recall Only')),
  vins text,
  notes text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index accounts_account_rep_idx on accounts(account_rep);
create index accounts_market_idx on accounts(market);
create trigger accounts_updated_at
  before update on accounts
  for each row execute function set_updated_at();

-- Account leads: pre-customer prospects. Two workflows on one table:
--   lead_type = 'cold' — cold-call list (default for new rows)
--   lead_type = 'warm' — actively engaged prospects; uses last_contacted_at
--                        and interest_level (R/Y/G) for follow-up tracking.
create table account_leads (
  id uuid primary key default gen_random_uuid(),
  company_name text not null,
  market text not null,
  account_rep text not null,
  phone text,
  lead_source text check (lead_source is null or lead_source in ('Sales', 'Service', 'Parts', 'Visual', 'Other')),
  lead_source_other text,
  source_contact text,
  notes text,
  lead_type text not null default 'cold' check (lead_type in ('cold', 'warm')),
  last_contacted_at date,
  interest_level text not null default 'Y' check (interest_level in ('R', 'Y', 'G')),
  fleet_manager text,
  fleet_manager_email text,
  last_attempt_at date,
  last_attempt_outcome text check (last_attempt_outcome is null or last_attempt_outcome in ('made_contact', 'left_voicemail')),
  last_attempt_note text,
  closed_at timestamptz,
  closed_reason text,
  converted_at timestamptz,
  converted_account_id uuid references accounts(id) on delete set null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index account_leads_account_rep_idx on account_leads(account_rep);
create index account_leads_lead_type_idx on account_leads(lead_type);
create index account_leads_closed_at_idx on account_leads(closed_at);
create trigger account_leads_updated_at
  before update on account_leads
  for each row execute function set_updated_at();

-- Wire the schedule -> account FK now that `accounts` exists.
alter table schedules
  add constraint schedules_account_id_fkey
  foreign key (account_id) references accounts(id) on delete set null;
create index schedules_account_id_idx on schedules(account_id);

-- Mobile keys: one row per key cut by the mobile service team. Tracks the
-- vehicle, parts + costs, and offset eligibility. Derived totals (parts
-- total, total cost) are computed in the app, not stored.
create table mobile_keys (
  id uuid primary key default gen_random_uuid(),
  cut_date date,
  end_user text not null check (end_user in ('Internal', 'Customer')),
  -- Where the job came from: RS = route sheet, UCM = used car manager.
  source text not null default 'UCM' check (source in ('RS', 'UCM', 'Sales')),
  customer_name text not null,
  -- Optional person attached to an Internal key (car already sold, key cut at
  -- the buyer's house). Only meaningful when end_user = 'Internal'; rendered as
  -- "FB Chevrolet - Mark Macy" on the list pages, blank falls back to the store.
  internal_contact text,
  ro_number text,
  vin text not null,
  year integer not null check (year between 2000 and 2100),
  make text not null,
  model text not null,
  -- Odometer. Route Sheet keys arrive with it; otherwise typed on the form.
  mileage integer check (mileage is null or mileage >= 0),
  key_type text not null check (key_type in ('Fob', 'Turnkey', 'Flip Key')),
  key_fob_part_number text,
  key_fob_cost numeric(10, 2),
  key_blank_part_number text,
  key_blank_cost numeric(10, 2),
  programming_cost numeric(10, 2) not null default 60.00,
  offset_eligible boolean not null default true,
  -- Per-row "done" flag. Default false (pending); rep marks done via the
  -- leftmost "Complete" checkbox on the list page. Pending rows render grey.
  status_done boolean not null default false,
  -- Per-row "Ordered" flag. Toggled by a checkbox column on the list page.
  -- Default false.
  ordered boolean not null default false,
  -- Per-row "Key Code" tracking, surfaced by the checkbox column between
  -- Ordered and Complete on the list page. key_code is the checkbox state;
  -- key_code_value holds the actual key code text, entered via a modal that
  -- opens when the checkbox is clicked. Default false / null.
  key_code boolean not null default false,
  key_code_value text,
  -- Per-row "Closed" flag: the RO has been closed out. Rightmost of the four
  -- tracking checkboxes (Ordered, Key Code, Complete, Closed).
  ro_closed boolean not null default false,
  -- "Mark Unable" on the edit form: we had the key and tried everything but it
  -- didn't work. Row shows light red; left out of the Analytics totals and
  -- listed separately there, since we eat the parts cost.
  unable boolean not null default false,
  -- "Sublet" on the edit form: another dealership did the programming but the
  -- job still got done. Counts in the Analytics totals like any other key.
  -- Mutually exclusive with unable (the app clears one when setting the other).
  sublet boolean not null default false,
  -- "Skipped" on the edit form: never ordered, we already knew we couldn't do
  -- it. Listed in its own table under the Key Database; left out of Analytics.
  -- Mutually exclusive with unable and sublet.
  skipped boolean not null default false,
  -- Free-text notes per key. Surfaced as a textarea on the add/edit form,
  -- and as a hover popover (notepad icon next to customer name) on the list
  -- page when non-empty.
  notes text,
  -- Manual display order on the Key Database page. Reps drag rows up/down;
  -- the list query sorts by sort_order asc only. New rows are inserted with
  -- min(sort_order) - 1 so they land at the top.
  sort_order integer not null default 0,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index mobile_keys_cut_date_idx on mobile_keys(cut_date desc);
create index mobile_keys_vin_idx on mobile_keys(vin);
create index mobile_keys_sort_order_idx on mobile_keys(sort_order);
create trigger mobile_keys_updated_at
  before update on mobile_keys
  for each row execute function set_updated_at();

-- Ford Vehicle Ownership Verification Form, attached to a key. The "Form"
-- button in the Key Code modal generates it once and saves the PDF here; every
-- later click opens this saved copy (same date, same signature) rather than
-- making a new one. One per key; deleting the key deletes its form.
create table mobile_key_ownership_forms (
  key_id uuid primary key references mobile_keys(id) on delete cascade,
  form_date date not null,
  filename text not null,
  pdf_b64 text not null,
  created_at timestamptz not null default now()
);

-- Key code contacts: backs the "Key Code Contacts" page under Mobile Keys.
-- Free-text reference list of who to reach out to at each store for a key
-- code. Every column is nullable -- rows are typed in inline.
create table key_code_contacts (
  id uuid primary key default gen_random_uuid(),
  store text,
  name text,
  email text,
  notes text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create trigger key_code_contacts_updated_at
  before update on key_code_contacts
  for each row execute function set_updated_at();

-- Key Notepad (Mobile Keys -> Key Notepad): one free-text scratchpad, mainly
-- for keys we couldn't do and deleted, so nobody reorders them. Single row.
create table key_notepad (
  id smallint primary key default 1 check (id = 1),
  body text not null default '',
  updated_at timestamptz not null default now()
);
create trigger key_notepad_updated_at
  before update on key_notepad
  for each row execute function set_updated_at();

-- Xtime Tech Report: one row per uploaded month of the Xtime "Technician RO /
-- ASR Report Totals" export. `techs` holds every tech in the file (not just
-- mobile techs) so roster changes apply retroactively. Re-uploading a month
-- replaces it (upsert on period_start).
create table xtime_tech_reports (
  id uuid primary key default gen_random_uuid(),
  period_start date not null unique,
  period_end date not null,
  filename text,
  techs jsonb not null default '[]'::jsonb,
  uploaded_at timestamptz not null default now()
);

-- KPI Tracker: one row per month of Ford's weekly mobile-service KPI export.
-- Weekly files are month-to-date; re-uploading a month replaces its data
-- (upsert on period_start) but keeps `settings` ({store code: {active_techs,
-- offset_value}}, edited on the page). `stores` keeps every Ford column raw.
create table kpi_reports (
  id uuid primary key default gen_random_uuid(),
  period_start date not null unique,
  days_elapsed int not null,
  work_days int not null,
  filename text,
  columns jsonb not null default '{}'::jsonb,
  stores jsonb not null default '[]'::jsonb,
  settings jsonb not null default '{}'::jsonb,
  uploaded_at timestamptz not null default now()
);

-- EOS Scorecard. kpi_report_weeks keeps one row per weekly Ford KPI upload
-- (kpi_reports only keeps the newest snapshot per month) so the scorecard can
-- show a column per Monday; `as_of` is the date in the file name.
-- kpi_scorecards holds the hand-entered half for a month: `goals` {row key:
-- number}, `notes` {row key: text}, `manual` {as_of: {vans, techs}}.
create table kpi_report_weeks (
  id uuid primary key default gen_random_uuid(),
  period_start date not null,
  as_of date not null,
  days_elapsed int not null,
  work_days int not null,
  filename text,
  stores jsonb not null default '[]'::jsonb,
  uploaded_at timestamptz not null default now(),
  unique (period_start, as_of)
);
create index kpi_report_weeks_period_idx on kpi_report_weeks (period_start);

create table kpi_scorecards (
  id uuid primary key default gen_random_uuid(),
  period_start date not null unique,
  goals jsonb not null default '{}'::jsonb,
  notes jsonb not null default '{}'::jsonb,
  manual jsonb not null default '{}'::jsonb,
  updated_at timestamptz not null default now()
);

-- Monthly Goals: one row per month defining that month's targets, read by both
-- the KPI Tracker and the EOS Scorecard. `stores` = {P&A code: {active_techs,
-- forecast}} (active techs aren't in Ford's file; forecast is the store's RO
-- goal), `goals` = {avg_ro_value, commercial_mix}. A month with no row inherits
-- the newest earlier one.
create table kpi_monthly_goals (
  id uuid primary key default gen_random_uuid(),
  period_start date not null unique,
  stores jsonb not null default '{}'::jsonb,
  goals jsonb not null default '{}'::jsonb,
  updated_at timestamptz not null default now()
);
