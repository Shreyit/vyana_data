-- Each installation's most recent IANA time zone (from ring_info), used to assign readings to the
-- user's local day. Installations that never sent ring_info fall back to UTC in the marts.
select iid, tz
from (
    select
        cast(iid as varchar) as iid,
        nullif(cast(tz as varchar), '') as tz,
        row_number() over (partition by iid order by ts desc, received_at desc) as rn
    from {{ source('lake', 'ring_info') }}
)
where rn = 1 and tz is not null
