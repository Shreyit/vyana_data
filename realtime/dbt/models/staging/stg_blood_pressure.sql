select
    cast(ts as timestamptz) as ts,
    cast(iid as varchar) as iid,
    cast(sys as integer) as systolic_mmhg,
    cast(dia as integer) as diastolic_mmhg,
    cast(mode as varchar) as mode,
    cast(seq as bigint) as seq,
    cast(received_at as timestamptz) as received_at
from {{ source('lake', 'blood_pressure') }}
qualify row_number() over (partition by ts, iid order by received_at desc nulls last, seq desc) = 1
