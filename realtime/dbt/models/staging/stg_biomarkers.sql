select
    cast(ts as timestamptz) as ts,
    cast(iid as varchar) as iid,
    cast(marker as varchar) as marker,
    cast(value as double) as value,
    cast(mode as varchar) as mode,
    cast(seq as bigint) as seq,
    cast(received_at as timestamptz) as received_at
from {{ source('lake', 'biomarkers') }}
qualify row_number() over (partition by ts, iid, marker order by received_at desc nulls last, seq desc) = 1
