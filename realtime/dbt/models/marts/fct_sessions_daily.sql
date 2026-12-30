select
    iid,
    cast(timezone(coalesce(tz, 'UTC'), ts) as date) as day,
    kind,
    count(*) as session_count,
    sum(date_diff('microsecond', ts, end_ts) / 60000000.0) as session_minutes
from {{ ref('stg_sessions') }} left join {{ ref('stg_user_timezones') }} using (iid)
group by iid, day, kind
