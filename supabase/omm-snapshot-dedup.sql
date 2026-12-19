-- DE-ORBIT only. Run this in the DE-ORBIT Supabase project before deploying
-- backend code that uses on_conflict=norad_id,epoch_utc.
-- Keep the most recently captured copy for each NORAD ID + OMM epoch.
begin;

with ranked as (
  select id,
         row_number() over (
           partition by norad_id, epoch_utc
           order by captured_at_utc desc, id desc
         ) as duplicate_rank
  from public.omm_snapshots
)
delete from public.omm_snapshots as snapshots
using ranked
where snapshots.id = ranked.id
  and ranked.duplicate_rank > 1;

create unique index if not exists omm_snapshots_norad_epoch_uidx
  on public.omm_snapshots (norad_id, epoch_utc);

commit;
