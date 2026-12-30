select
    cast(ts as timestamptz) as ts,
    cast(iid as varchar) as iid,
    cast(metric as varchar) as metric,
    case when metric = 'hr' then cast(value as double) end as hr_bpm,
    case when metric = 'hrv' then cast(value as double) end as hrv_rmssd_ms,
    case when metric = 'spo2' then cast(value as double) end as spo2_pct,
    case when metric = 'resp' then cast(value as double) end as resp_brpm,
    case when metric = 'temp' then cast(value as double) end as skin_temp_c,
    case when metric = 'distance_m' then cast(value as double) end as distance_m,
    case when metric = 'kcal' then cast(value as double) end as kcal,
    cast(seq as bigint) as seq,
    cast(received_at as timestamptz) as received_at
from {{ source('lake', 'vitals') }}
qualify row_number() over (
    partition by ts, iid, metric order by received_at desc nulls last, seq desc, value desc
) = 1
