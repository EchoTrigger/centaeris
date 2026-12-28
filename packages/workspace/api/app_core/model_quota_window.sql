-- Admission passes the current time and expiry=false for the start of the
-- window. Cleanup passes the original admission time and expiry=true for
-- the first instant this receipt no longer counts against this rule.
CASE r."windowKind"
    WHEN 'rolling' THEN quota_time.at + CASE WHEN quota_time.expiry THEN 1 ELSE -1 END
                                        * make_interval(secs => r."durationSeconds")
    WHEN 'fixed' THEN date_bin(make_interval(secs => r."durationSeconds"), quota_time.at, r."anchorAt")
                      + CASE WHEN quota_time.expiry THEN make_interval(secs => r."durationSeconds")
                             ELSE interval '0' END
    ELSE (
        -- Resolve each period in local time. Clamp a monthly reset
        -- to its last day without moving the next month's reset.
        SELECT CASE WHEN quota_time.expiry THEN min(boundary) FILTER (WHERE boundary > quota_time.at)
                    ELSE max(boundary) FILTER (WHERE boundary <= quota_time.at) END
        FROM (VALUES (-1), (0), (1)) AS adjacent(n)
        CROSS JOIN LATERAL (
            SELECT date_trunc(r."windowKind", quota_time.at AT TIME ZONE r."timeZone")
                + adjacent.n * CASE r."windowKind"
                    WHEN 'day' THEN interval '1 day'
                    WHEN 'week' THEN interval '1 week'
                    WHEN 'month' THEN interval '1 month'
                END AS first_day
        ) period
        CROSS JOIN LATERAL (
            SELECT (
                least(first_day + (r."resetDay" - 1) * interval '1 day',
                      first_day + interval '1 month - 1 day')
                + make_interval(mins => r."resetMinute")
            ) AT TIME ZONE r."timeZone" AS boundary
        ) local_reset
    )
END
