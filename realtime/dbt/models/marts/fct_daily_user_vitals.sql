with vitals as (
    select
        iid,
        cast(timezone(coalesce(tz, 'UTC'), ts) as date) as day,
        quantile_cont(hr_bpm, 0.10) as resting_hr_bpm,
        avg(hr_bpm) as mean_hr_bpm,
        avg(hrv_rmssd_ms) as mean_hrv_rmssd_ms,
        avg(spo2_pct) as mean_spo2_pct,
        avg(resp_brpm) as mean_resp_brpm,
        avg(skin_temp_c) as mean_skin_temp_c,
        sum(distance_m) as total_distance_m,
        sum(kcal) as total_kcal
    from {{ ref('stg_vitals') }} left join {{ ref('stg_user_timezones') }} using (iid)
    group by iid, day
),
steps as (
    select
        iid,
        cast(timezone(coalesce(tz, 'UTC'), ts) as date) as day,
        sum(step_count) as total_steps
    from {{ ref('stg_steps') }} left join {{ ref('stg_user_timezones') }} using (iid)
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
    vitals.mean_skin_temp_c,
    vitals.total_distance_m,
    vitals.total_kcal,
    steps.total_steps
from vitals
full outer join steps on vitals.iid = steps.iid and vitals.day = steps.day
