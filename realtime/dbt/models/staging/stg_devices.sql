select
    cast(ts as timestamptz) as ts,
    cast(iid as varchar) as iid,
    cast(kv as integer) as kv,
    cast(consent as varchar) as consent
from {{ source('lake', 'devices') }}
qualify row_number() over (
    partition by ts, iid order by kv desc, consent
) = 1
