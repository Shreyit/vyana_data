with observations as (
    select
        coalesce(vitals.iid, sleep.iid) as iid,
        coalesce(vitals.day, sleep.night_date) as day,
        vitals.mean_hrv_rmssd_ms,
        vitals.resting_hr_bpm,
        sleep.total_sleep_minutes
    from {{ ref('fct_daily_user_vitals') }} as vitals
    full outer join {{ ref('fct_sleep_nights') }} as sleep
        on vitals.iid = sleep.iid and vitals.day = sleep.night_date
)
select
    iid,
    day,
    regr_slope(
        mean_hrv_rmssd_ms, date_diff('day', date '1970-01-01', day)
    ) over trailing_week as hrv_trend_ms_per_day,
    sum(
        case when total_sleep_minutes is not null then greatest(480 - total_sleep_minutes, 0) end
    ) over trailing_week as sleep_debt_minutes_7d,
    resting_hr_bpm - avg(resting_hr_bpm) over (
        partition by iid order by day
        range between interval '28 days' preceding and interval '1 day' preceding
    ) as resting_hr_delta_bpm
from observations
window trailing_week as (
    partition by iid order by day range between interval '6 days' preceding and current row
)
