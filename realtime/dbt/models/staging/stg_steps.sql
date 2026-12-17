select
    cast(ts as timestamptz) as ts,
    cast(iid as varchar) as iid,
    cast(count as bigint) as step_count,
    cast(dur_s as integer) as duration_s,
    cast(seq as bigint) as seq,
    cast(received_at as timestamptz) as received_at
from {{ source('lake', 'steps') }}
qualify row_number() over (
    partition by ts, iid order by received_at desc nulls last, seq desc, count desc, dur_s desc
) = 1
