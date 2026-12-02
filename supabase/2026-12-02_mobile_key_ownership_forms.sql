-- Ford Vehicle Ownership Verification Form, attached to a key. The "Form"
-- button in the Key Code modal generates it once and saves the PDF here; every
-- later click opens this saved copy (same date, same signature) rather than
-- making a new one. One per key; deleting the key deletes its form.
create table if not exists mobile_key_ownership_forms (
  key_id uuid primary key references mobile_keys(id) on delete cascade,
  form_date date not null,
  filename text not null,
  pdf_b64 text not null,
  created_at timestamptz not null default now()
);
