# offlake

Copies the 11 `tracking` tables that [offsim](../offsim/) fills from PostgreSQL
to Parquet files on HDFS, and creates a Hive table for each. The data arrives
unchanged: no joins, no calculations. Fact and dimension tables come later and
will be built from these tables.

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

## Run it

From the repository root. `offball_sim` needs data first; see
[Quick start](../../README.md#quick-start).

```bash
make lake-build               # 1. Build the ETL image: first time only
make lake-up PULL=missing     # 2. Start HDFS and the metastore, and download them the first time
make lake-load                # 3. Copy offball_sim to the lake
make lake-verify              # 4. Compare every row with offball_sim
make down                     # 5. Stop everything; the data is kept
```

After the first time, steps 3 and 4 are enough: they start PostgreSQL, HDFS and
the metastore if needed. Run step 1 again only when `pyproject.toml`, `uv.lock`
or the `Dockerfile` changes. The source code is mounted, so a code change needs
no build.

The first build downloads about 90 MB, and the lake images are about 1 GB.

`make lake-verify` ends with `the lake equals the source`, or lists the
differences and fails. It compares with PostgreSQL as it is *now*, so differences
are expected if the simulator has run since the last load.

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

Only read with it. Nothing stops an `INSERT` or `DROP TABLE` here. It would not
reach PostgreSQL, and `make lake-load` puts the lake tables back.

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
- **Local use only.** HDFS, the metastore and HiveServer2 have no login, so their
  ports are open on `127.0.0.1` only. The Hadoop 3.2.1 images are old and unmaintained.

## The tables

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
```

[.env.example](../../.env.example) shows how to change the Hadoop version. Only
3.2.1 has been tested.

## Tests

```bash
uv run pytest packages/offlake
```

The tests that need PostgreSQL or the lake are skipped when those are not
running. They use their own database, HDFS folder and Hive database.

## Layout

| Module | Role |
|---|---|
| `config` | every host, port and path, from environment variables |
| `tables` | the 11 tables, their keys and partitions |
| `typemap` | PostgreSQL types to Parquet and Hive types |
| `source` | the read-only snapshot, read in batches |
| `hdfs` | upload, list and delete files |
| `metastore` | create Hive tables and point them at new files |
| `load`, `verify`, `cli` | the two commands |
