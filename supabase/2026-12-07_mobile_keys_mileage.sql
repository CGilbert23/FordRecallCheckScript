-- Odometer reading for the car the key is for. Route Sheet keys arrive with it
-- (notify-key-needed copies the car's mileage on insert); everything else is
-- typed on the add/edit form, and blank shows as "--" on the Key Database.
-- Run this BEFORE deploying the Route Sheet change that sends `mileage`, or
-- its insert fails on the unknown column (the key row would be skipped).
alter table mobile_keys add column if not exists mileage integer
  check (mileage is null or mileage >= 0);
