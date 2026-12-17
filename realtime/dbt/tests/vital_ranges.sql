select *
from {{ ref('stg_vitals') }}
where (metric = 'hr' and (hr_bpm is null or hr_bpm not between 30 and 220))
   or (metric = 'hrv' and (hrv_rmssd_ms is null or hrv_rmssd_ms not between 5 and 250))
   or (metric = 'spo2' and (spo2_pct is null or spo2_pct not between 80 and 100))
   or (metric = 'resp' and (resp_brpm is null or resp_brpm not between 6 and 40))
