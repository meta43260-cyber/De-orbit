-- DE-ORBIT only. Run once in the NEW Supabase project created for DE-ORBIT.
-- This schema is independent of Rocket Planner.

create table if not exists public.satellite_catalog (
  norad_id bigint primary key check (norad_id between 1 and 999999),
  object_name text not null,
  first_seen_at timestamptz not null default now(),
  last_seen_at timestamptz not null default now()
);

create table if not exists public.omm_snapshots (
  id bigint generated always as identity primary key,
  norad_id bigint not null references public.satellite_catalog(norad_id) on delete cascade,
  object_name text not null,
  epoch_utc timestamptz not null,
  captured_at_utc timestamptz not null default now(),
  source text not null default 'Unknown',
  source_url text not null default '',
  omm_fields jsonb not null,
  raw_response jsonb not null
);

create index if not exists omm_snapshots_norad_captured_idx
  on public.omm_snapshots (norad_id, captured_at_utc desc);
create index if not exists omm_snapshots_norad_epoch_idx
  on public.omm_snapshots (norad_id, epoch_utc desc);

-- One immutable OMM snapshot per catalog object and GP epoch.
create unique index if not exists omm_snapshots_norad_epoch_uidx
  on public.omm_snapshots (norad_id, epoch_utc);

-- Access is server-side only through the DE-ORBIT service-role key.
alter table public.satellite_catalog enable row level security;
alter table public.omm_snapshots enable row level security;

-- No anon/authenticated policies are intentionally created.


-- Latest confirmed re-entry state plus the latest TIP message only.
-- One row per NORAD ID; unconfirmed checks are cached without storing TIP history.
create table if not exists public.reentry_status (
  norad_id bigint primary key references public.satellite_catalog(norad_id) on delete cascade,
  object_name text not null,
  reentry_confirmed boolean not null default false,
  decay_date date,
  confirmation_source text,
  satcat_record jsonb,
  latest_tip jsonb,
  checked_at_utc timestamptz not null default now(),
  tip_checked_at_utc timestamptz,
  updated_at_utc timestamptz not null default now()
);

create index if not exists reentry_status_confirmed_idx
  on public.reentry_status (reentry_confirmed, decay_date desc);

alter table public.reentry_status enable row level security;
