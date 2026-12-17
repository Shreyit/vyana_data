select iid, ts, 'steps' as reading_type
from {{ ref('stg_steps') }}
where step_count < 0 or duration_s not between 1 and 86400
   or step_count > duration_s * 5

union all

select iid, ts, 'sleep' as reading_type
from {{ ref('stg_sleep') }}
where end_ts <= ts or end_ts > ts + interval '12 hours'

union all

select iid, ts, 'session' as reading_type
from {{ ref('stg_sessions') }}
where end_ts <= ts or end_ts > ts + interval '6 hours'
