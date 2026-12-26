# offlake

Copies the 11 `tracking` tables that [offsim](../offsim/) fills from PostgreSQL
to Parquet files on HDFS, and creates a Hive table for each. The data arrives
unchanged: no joins, no calculations. A second step builds a
[star schema](#the-star-schema) from these raw tables, for reports.

**The source is only read.** Every read runs in a read-only transaction, as a
database role that can only `SELECT`.

## How the data flows

```mermaid
flowchart LR
    subgraph source [Source]
        PG[("PostgreSQL<br/>offball_sim")]
    end
    subgraph etl [offlake container]
        READ["Read 50,000 rows<br/>at a time"] --> FILE["Write Parquet<br/>and check the row count"]
    end
    subgraph lake [Lake]
        HDFS[("HDFS<br/>Parquet files")]
        HMS[("Hive Metastore<br/>table definitions")]
    end
    PG -->|"1. one snapshot"| READ
    FILE -->|"2. upload all files"| HDFS
    FILE -->|"3. then point the tables at them"| HMS
    HMS -.->|"says where the files are"| HDFS
```

HDFS holds the data. The metastore holds only each table's columns, types and
folders.

1. **Read.** All tables are read in one snapshot, so they show the same moment
   even if the simulator is writing.
2. **Write.** Every file is written and its row count checked against the source.
3. **Publish.** Only then do the Hive tables switch to the new files.
4. **Clean up.** The files of the previous load are deleted.

If a load fails before step 3, the tables still point at the previous files.
Run it again: the next load also removes what the failed one left behind.

`make star-build` then reads the raw tables back from HDFS, works out the star
tables with [DuckDB](https://duckdb.org/), checks them, and publishes them in the
same order: write all files, switch the tables, delete the old files.

## Run it

From the repository root. `offball_sim` needs data first; see
[Quick start](../../README.md#quick-start).

```bash
make lake-build               # 1. Build the ETL image: first time only
make lake-up PULL=missing     # 2. Start HDFS and the metastore, and download them the first time
make lake-load                # 3. Copy offball_sim to the lake
make lake-verify              # 4. Compare every row with offball_sim
make star-build               # 5. Build the star schema from the lake
make star-verify              # 6. Compare the star schema with the lake
make down                     # 7. Stop everything; the data is kept
```

After the first time, steps 3 to 6 are enough: they start the services they
need. Run them in this order, one at a time. Run step 1 again only when
`pyproject.toml`, `uv.lock` or the `Dockerfile` changes. The source code is
mounted, so a code change needs no build.

The first build downloads about 90 MB, and the lake images are about 1 GB.

`make lake-verify` ends with `the lake equals the source`, or lists the
differences and fails. It compares with PostgreSQL as it is *now*, so differences
are expected if the simulator has run since the last load.

`make star-verify` ends with `the star schema equals the raw tables`, or fails in
the same way. It works out every value again with separate code. If the lake was
loaded after the last build, it says so: run `make star-build` again.

## The star schema

The raw tables are copies of the source, so most questions need several joins
and a few rules, such as which delivery of a match counts. `make star-build`
applies those rules once and writes seven tables that are easy to query. It
reads only the lake, never PostgreSQL.

```mermaid
erDiagram
    dim_match       ||--o{ fact_off_ball_action : "match_id"
    dim_date        ||--o{ fact_off_ball_action : "date_key"
    dim_player      ||--o{ fact_off_ball_action : "player_id"
    dim_action_type ||--o{ fact_off_ball_action : "off_ball_action_type_id"
    dim_pitch_zone  ||--o{ fact_off_ball_action : "primary_zone_id"
    fact_off_ball_action ||--o{ bridge_action_zone : "off_ball_action_id"
    dim_pitch_zone  ||--o{ bridge_action_zone : "pitch_zone_id"
```

Hive database `star_tracking`, files under `/lake/star/tracking`, no partitions.

| Table | One row is | Holds |
|---|---|---|
| `fact_off_ball_action` | one off-ball action | the keys above, the player's team and shirt number in that match, how it was detected, and its period, start clock and duration |
| `bridge_action_zone` | one zone that one action touched | `is_primary` marks the zone that is also in the fact table |
| `dim_match` | one match | teams, kickoff in UTC, pitch size |
| `dim_date` | one day | year, quarter, month, weekday; whole years, from the first match to the last |
| `dim_player` | one player | name, and the ids in Hudl and SuccessFactors |
| `dim_action_type` | one kind of action | name, and in or out of possession |
| `dim_pitch_zone` | one pitch zone | name and borders, plus one row `-1`, "Unknown" |

Team and shirt number are in the fact table, not in `dim_player`, because they
can change from match to match.

### The primary zone

An action can touch several zones, and zones overlap: the penalty box is inside
the final third. To count each action once, the fact table keeps one zone,
**the third of the pitch where the action started**.

1. Only the defensive, middle and final third can be the primary zone. The
   penalty box and the half-spaces are only in the bridge.
2. If the action touched one third, it is that one.
3. If it touched several, it is the one it entered first.
4. If it touched several and the time of any is missing, or it touched none, the
   zone is `-1`, "Unknown". Actions coded by an analyst have no times.

So use `primary_zone_id` to count actions, and the bridge to ask which actions
touched a zone. Joining the fact table to the bridge repeats an action once for
each zone, so do not sum or count the fact table after that join.

## Query it with SQL

Optional. HiveServer2 runs SQL on the lake tables, and is started separately
because it needs more memory than the rest of the lake together.

```bash
make hive-up PULL=missing     # Start it; the first time it downloads about 1.6 GB
make hive-sql                 # Open a SQL prompt; leave it with !quit
make hive-down                # Stop it; the lake keeps running
```

The lake must have been loaded once. PostgreSQL is not needed. The first query
takes about 15 seconds, because the engine starts with it; later ones take a few
seconds. The `INFO` lines are normal: the result is the table at the end.

### Queries on the raw tables

Five queries to paste into the prompt, from easy to harder:

**1. Count the rows.** Every position of every player.

```sql
SELECT count(*) AS positions
FROM player_frame_position;
```

**2. Read a table.** Kickoff times are UTC.

```sql
SELECT match_id, home_team_name, away_team_name, kickoff_at
FROM match
ORDER BY kickoff_at;
```

**3. Join and group.** How often each kind of off-ball action happened.

```sql
SELECT t.name, t.phase, count(*) AS actions
FROM off_ball_action a
JOIN off_ball_action_type t ON t.off_ball_action_type_id = a.off_ball_action_type_id
GROUP BY t.name, t.phase
ORDER BY actions DESC;
```

**4. Join the big table.** The ten fastest players. A match can be delivered more
than once; `is_current AND is_primary` keeps one delivery, so nothing is counted
twice.

```sql
SELECT c.match_id, s.team_side, s.shirt_number, max(p.speed_mps) AS top_speed_mps
FROM player_frame_position p
JOIN capture c ON c.capture_id = p.part_capture_id
JOIN match_squad s ON s.match_id = c.match_id AND s.player_id = p.player_id
WHERE c.is_current AND c.is_primary
GROUP BY c.match_id, s.team_side, s.shirt_number
ORDER BY top_speed_mps DESC, c.match_id, s.team_side, s.shirt_number
LIMIT 10;
```

**5. Rank within groups.** The three players of each team who covered the most
distance in each match. A frame lasts `1 / frames_per_second` seconds, and
distance is speed times time.

```sql
WITH covered AS (
  SELECT c.match_id, s.team_side, s.shirt_number,
         sum(p.speed_mps / c.frames_per_second) AS metres
  FROM player_frame_position p
  JOIN capture c ON c.capture_id = p.part_capture_id
  JOIN match_squad s ON s.match_id = c.match_id AND s.player_id = p.player_id
  WHERE c.is_current AND c.is_primary
  GROUP BY c.match_id, s.team_side, s.shirt_number
),
ranked AS (
  SELECT match_id, team_side, shirt_number, metres,
         rank() OVER (PARTITION BY match_id, team_side ORDER BY metres DESC) AS place
  FROM covered
)
SELECT match_id, team_side, place, shirt_number, round(metres) AS metres
FROM ranked
WHERE place <= 3
ORDER BY match_id, team_side, place;
```

### Queries on the star tables

The prompt opens in `raw_tracking`, so switch first:

```sql
USE star_tracking;
```

**1. Actions per match.** The match, the date and the count.

```sql
SELECT m.match_id, d.full_date, d.weekday_name, m.home_team_name, m.away_team_name,
       count(*) AS actions
FROM fact_off_ball_action f
JOIN dim_match m ON m.match_id = f.match_id
JOIN dim_date d ON d.date_key = f.date_key
GROUP BY m.match_id, d.full_date, d.weekday_name, m.home_team_name, m.away_team_name
ORDER BY m.match_id;
```

**2. Kinds of action, and how long they last.** Actions that an analyst coded have
no duration; `avg` skips them, and `with_a_time` says how many are left.

```sql
SELECT t.phase, t.name, count(*) AS actions, count(f.duration_s) AS with_a_time,
       round(avg(f.duration_s), 2) AS average_s
FROM fact_off_ball_action f
JOIN dim_action_type t ON t.off_ball_action_type_id = f.off_ball_action_type_id
GROUP BY t.phase, t.name
ORDER BY actions DESC, t.name;
```

**3. Where each team's actions start.** One zone for each action, so the counts
add up to the number of actions.

```sql
SELECT f.team_name, z.name AS starting_third, count(*) AS actions
FROM fact_off_ball_action f
JOIN dim_pitch_zone z ON z.pitch_zone_id = f.primary_zone_id
GROUP BY f.team_name, z.name
ORDER BY f.team_name, actions DESC, starting_third;
```

**4. Every zone that actions touched.** Uses the bridge. An action is counted once
in each zone it touched, so the counts add up to more than the number of actions.

```sql
SELECT z.name AS zone_name, count(*) AS actions_that_touched_it,
       sum(CASE WHEN b.is_primary THEN 1 ELSE 0 END) AS started_in_it
FROM bridge_action_zone b
JOIN dim_pitch_zone z ON z.pitch_zone_id = b.pitch_zone_id
GROUP BY z.name
ORDER BY actions_that_touched_it DESC, zone_name;
```

**5. The three busiest players of each team in each match.** Players with the same
count share a place, so a team can have more than three rows.

```sql
WITH counted AS (
  SELECT f.match_id, f.team_name, f.shirt_number, p.display_name, count(*) AS actions,
         rank() OVER (PARTITION BY f.match_id, f.team_name ORDER BY count(*) DESC) AS place
  FROM fact_off_ball_action f
  JOIN dim_player p ON p.player_id = f.player_id
  GROUP BY f.match_id, f.team_name, f.shirt_number, p.display_name
)
SELECT match_id, team_name, place, shirt_number, display_name, actions
FROM counted
WHERE place <= 3
ORDER BY match_id, team_name, place, shirt_number;
```

Only read with the prompt. Nothing stops an `INSERT` or `DROP TABLE` here. It
would not reach PostgreSQL; `make lake-load` puts the raw tables back, and
`make star-build` the star tables.

## Memory

Measured with `docker stats` on 22 December 2026, on a laptop where Docker had
4 GB. The load copied test data as large as `offball_sim`: 792,000 positions.

| Service | Idle | Highest during a load or verify | Limit |
|---|--:|--:|--:|
| `namenode` | 173 MiB | 276 MiB | 512 MiB |
| `datanode` | 137 MiB | 179 MiB | 512 MiB |
| `metastore` | 314 MiB | 434 MiB | 768 MiB |
| `postgres` | 86 MiB | 278 MiB | none |
| `offlake` | not running | 394 MiB | 768 MiB |
| **All together** | **711 MiB** | **1,548 MiB** | |
| `hiveserver2`, optional | 340 MiB | 1,365 MiB | 1,536 MiB |
| **All, with a load and SQL at once** | | **2,569 MiB** | |

The first six rows show the highest values from two runs. All values were read
about every two seconds, so a shorter peak can be missed. The services do not
all peak at once, which is why the total is less than the sum of the rows. In
those runs a load took 24 and 56 seconds, and a verify 16 seconds.

The HiveServer2 values include the SQL prompt, which runs in the same container.
After the first queries it keeps about 1.1 GB until `make hive-down`.

The star commands were measured on 26 December 2026, on the same laptop and also
with test data as large as `offball_sim`. They use the same container and limit
as a load, and do not need PostgreSQL.

| Command | Highest, first load | Highest, after a re-delivery | Time |
|---|--:|--:|--:|
| `star-build` | 186 MiB | 183 MiB | 5 to 7 s |
| `star-verify` | 177 MiB | 177 MiB | 3 to 4 s |

The first load had 792,000 positions, the second 1,254,000. Memory hardly
changes, because positions are not read, and of the frames only those that an
action uses are kept. HDFS and the metastore used up to 929 MiB together, so a
build needs about 1.1 GB in all. The values in this table were read about 50
times a second inside the container, counted as `docker stats` does. The time
leaves out starting the services.

## Known limits

- **One DataNode, replication 1.** Each HDFS block exists once. If the DataNode
  volume is lost, so is the lake. It can be rebuilt with `make lake-load`,
  because PostgreSQL stays the source of truth.
- **Full load only.** Every load copies all rows again, even if nothing changed,
  so its time grows with the source. Incremental loading is designed but not
  built; the partitions below are laid out for it.
- **No history.** A load replaces the previous one. A row deleted in PostgreSQL
  is gone from the lake after the next load.
- **SQL runs on one machine, one task at a time.** Fine for this data, not for
  much more. HiveServer2 can also change the tables, so only read with it.
- **Publishing is not one atomic step.** The tables switch one after another, so
  someone reading at that exact moment can see old and new data together.
- **The star schema is rebuilt whole**, and only by `make star-build`. A load does
  not update it. Like the lake, it has no history.
- **Nothing locks a build and a load apart.** A build stops without publishing if
  it sees that the raw tables changed, but do not run the two together, or two
  builds at once.
- **Action ids are not permanent.** When a detection model runs again, the source
  deletes its actions and creates new ones with new ids. Do not store
  `off_ball_action_id` outside the lake.
- **Some fact columns can be empty.** Actions coded by an analyst have no period,
  start clock, duration, model version or confidence. A player missing from the
  match squad has no team or shirt number.
- **The star holds actions only.** For positions, speed and distance, use the raw
  tables. `led_to_hudl_instance_id` points into Hudl, which is not in the lake.
- **Dates are UTC.** `date_key` is the UTC day of the kickoff, not the local one.
- **Hive does not enforce the keys** between the star tables. `make star-verify`
  checks them.
- **Local use only.** HDFS, the metastore and HiveServer2 have no login, so their
  ports are open on `127.0.0.1` only. The Hadoop 3.2.1 images are old and unmaintained.

## The raw tables

Hive database `raw_tracking`, files under `/lake/raw/tracking`.

| Tables | Partition |
|---|---|
| `frame`, `player_frame_position` | `part_capture_id`: one for each delivery of a match |
| `off_ball_action`, `off_ball_action_zone` | `part_match_id`: one for each match |
| `match`, `player`, `match_squad`, `capture`, `capture_period`, `off_ball_action_type`, `pitch_zone` | none |

```
/lake/raw/tracking/match/run_<snapshot time>/part-00000.parquet
/lake/raw/tracking/frame/part_capture_id=7/run_<snapshot time>/part-00000.parquet
```

The `part_*` columns exist only in Hive and the folder names. The files hold
exactly the source columns.

| PostgreSQL | Parquet | Hive |
|---|---|---|
| `smallint`, `integer`, `bigint` | integer of the same size | `SMALLINT`, `INT`, `BIGINT` |
| `boolean` | `BOOLEAN` | `BOOLEAN` |
| `numeric(p,s)` | `DECIMAL(p,s)` | `DECIMAL(p,s)` |
| `varchar(n)`, `char(n)`, `text`, `uuid` | `STRING` | `STRING` |
| `timestamptz` | `TIMESTAMP`, microseconds, UTC | `TIMESTAMP`, holding UTC |

Any other type stops the load before a file is written, instead of guessing.

## Settings

All are environment variables. The `make` commands set the right ones inside
Docker; the defaults are for running on the host.

| Variable | Default | Meaning |
|---|---|---|
| `ETL_SOURCE_DATABASE` | `offball_sim` | Database to copy |
| `ETL_BATCH_ROWS` | `50000` | Rows held in memory at a time |
| `LAKE_ROOT` | `/lake/raw/tracking` | HDFS folder |
| `HIVE_DATABASE` | `raw_tracking` | Hive database |
| `STAR_ROOT` | `/lake/star/tracking` | HDFS folder of the star schema. Must be outside `LAKE_ROOT` |
| `STAR_HIVE_DATABASE` | `star_tracking` | Hive database of the star schema |
| `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | `127.0.0.1`, `55432`, `offball`, `offball` | Source server |
| `HDFS_NAMENODE_HOST`, `HDFS_HTTP_PORT` | `127.0.0.1`, `9870` | HDFS |
| `HDFS_DATA_PORT` | `9864` | DataNode port on the host |
| `HDFS_DATA_PROXY` | `datanode:9864=127.0.0.1:9864` | How to reach the DataNode from the host. Empty inside Docker |
| `LAKE_FS` | `hdfs://namenode:8020` | HDFS address stored in the Hive tables |
| `HIVE_METASTORE_HOST`, `HIVE_METASTORE_PORT` | `127.0.0.1`, `9083` | Hive Metastore |

To run without the ETL container, start the services and use uv:

```bash
docker compose up -d --wait postgres
make lake-up
uv run offlake load
uv run offlake verify
uv run offlake star-build
uv run offlake star-verify
```

[.env.example](../../.env.example) shows how to change the Hadoop version. Only
3.2.1 has been tested.

## Tests

```bash
uv run pytest packages/offlake
```

The tests that need PostgreSQL or the lake are skipped when those are not
running. They use their own database, HDFS folder and Hive databases. One of them
runs the whole life of the data: load, build, deliver a match again, run the
detection again, load, build, verify.

## Layout

| Module | Role |
|---|---|
| `config` | every host, port and path, from environment variables |
| `tables` | the 11 tables, their keys and partitions |
| `typemap` | PostgreSQL types to Parquet and Hive types |
| `source` | the read-only snapshot, read in batches |
| `hdfs` | upload, list and delete files |
| `metastore` | create Hive tables and point them at new files |
| `load`, `verify` | copy the raw tables, and compare them with PostgreSQL |
| `star_tables` | the seven star tables, their columns and keys |
| `star_sql/` | one SQL file for each star table, and `primary_zone.sql` for the rule above |
| `star_build`, `star_verify` | build the star tables, and compare them with the raw ones |
| `cli` | the four commands |
