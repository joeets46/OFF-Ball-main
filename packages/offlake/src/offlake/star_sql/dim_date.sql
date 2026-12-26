-- One row per day, from 1 January of the first match year to 31 December of
-- the last. No raw table holds a calendar, so it is made here.
WITH years AS (
    SELECT min(year(kickoff_at)) AS first_year,
           max(year(kickoff_at)) AS last_year
    FROM match
),
days AS (
    SELECT CAST(unnest(generate_series(make_date(first_year, 1, 1),
                                       make_date(last_year, 12, 31),
                                       INTERVAL 1 DAY)) AS DATE) AS full_date
    FROM years
)
SELECT CAST(strftime(full_date, '%Y%m%d') AS INTEGER) AS date_key,   -- 20260207
       full_date,
       year(full_date)        AS year,
       quarter(full_date)     AS quarter,
       month(full_date)       AS month,
       monthname(full_date)   AS month_name,
       day(full_date)         AS day,
       isodow(full_date)      AS weekday,                            -- 1 is Monday
       dayname(full_date)     AS weekday_name,
       isodow(full_date) >= 6 AS is_weekend
FROM days
ORDER BY date_key
