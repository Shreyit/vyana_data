select
    iid,
    cast(timezone('UTC', ts) as date) as day,
    kind,
    count(*) as session_count,
    sum(date_diff('microsecond', ts, end_ts) / 60000000.0) as session_minutes
from {{ ref('stg_sessions') }}
group by iid, day, kind
