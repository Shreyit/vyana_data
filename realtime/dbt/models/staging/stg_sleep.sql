select
    cast(ts as timestamptz) as ts,
    cast(iid as varchar) as iid,
    cast(end_ts as timestamptz) as end_ts,
    cast(stage as varchar) as stage,
    cast(seq as bigint) as seq,
    cast(received_at as timestamptz) as received_at
from {{ source('lake', 'sleep') }}
qualify row_number() over (
    partition by ts, iid order by received_at desc nulls last, seq desc, end_ts desc, stage
) = 1
