select
    cast(ts as timestamptz) as ts,
    cast(iid as varchar) as iid,
    cast(end_ts as timestamptz) as end_ts,
    cast(kind as varchar) as kind,
    cast(name as varchar) as name,
    cast(seq as bigint) as seq,
    cast(received_at as timestamptz) as received_at
from {{ source('lake', 'sessions') }}
qualify row_number() over (
    partition by ts, iid order by received_at desc nulls last, seq desc, end_ts desc, kind, name
) = 1
