with intervals as (
    select iid, stage, timezone(coalesce(tz, 'UTC'), ts) as start_utc, timezone(coalesce(tz, 'UTC'), end_ts) as end_utc
    from {{ ref('stg_sleep') }} left join {{ ref('stg_user_timezones') }} using (iid)
),
windows as (
    select
        *,
        cast(start_utc + interval '12 hours' as date) as night_date,
        date_trunc('day', start_utc + interval '12 hours') + interval '12 hours' as cutoff
    from intervals
),
segments as (
    select iid, stage, night_date, start_utc, least(end_utc, cutoff) as end_utc
    from windows

    union all

    -- A contract-valid stage lasts at most 12 hours, so it crosses at most one noon boundary.
    select iid, stage, night_date + 1 as night_date, cutoff as start_utc, end_utc
    from windows
    where end_utc > cutoff
),
durations as (
    select
        iid, night_date, stage,
        date_diff('microsecond', start_utc, end_utc) / 60000000.0 as minutes
    from segments
),
nights as (
    select
        iid,
        night_date,
        sum(case when stage <> 'awake' then minutes else 0 end) as total_sleep_minutes,
        sum(case when stage = 'deep' then minutes else 0 end) as deep_minutes,
        sum(case when stage = 'rem' then minutes else 0 end) as rem_minutes,
        sum(case when stage = 'light' then minutes else 0 end) as light_minutes,
        sum(case when stage = 'awake' then minutes else 0 end) as awake_minutes
    from durations
    group by iid, night_date
)
select
    *,
    100.0 * total_sleep_minutes / nullif(total_sleep_minutes + awake_minutes, 0) as sleep_efficiency_pct
from nights
