with vitals as (
    select
        iid,
        cast(timezone('UTC', ts) as date) as day,
        quantile_cont(hr_bpm, 0.10) as resting_hr_bpm,
        avg(hr_bpm) as mean_hr_bpm,
        avg(hrv_rmssd_ms) as mean_hrv_rmssd_ms,
        avg(spo2_pct) as mean_spo2_pct,
        avg(resp_brpm) as mean_resp_brpm
    from {{ ref('stg_vitals') }}
    group by iid, day
),
steps as (
    select
        iid,
        cast(timezone('UTC', ts) as date) as day,
        sum(step_count) as total_steps
    from {{ ref('stg_steps') }}
    group by iid, day
)
select
    coalesce(vitals.iid, steps.iid) as iid,
    coalesce(vitals.day, steps.day) as day,
    vitals.resting_hr_bpm,
    vitals.mean_hr_bpm,
    vitals.mean_hrv_rmssd_ms,
    vitals.mean_spo2_pct,
    vitals.mean_resp_brpm,
    steps.total_steps
from vitals
full outer join steps on vitals.iid = steps.iid and vitals.day = steps.day
