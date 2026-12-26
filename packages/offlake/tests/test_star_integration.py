"""The star build on real PostgreSQL, HDFS and Hive Metastore, with test names only.

Skipped when a service is not running, like the tests of the load.
"""

import pyarrow.parquet as pq
import pytest
from lake_services import files, quiet

from offlake import cli
from offlake.hdfs import Hdfs, HdfsError
from offlake.load import run_load
from offlake.metastore import open_metastore
from offlake.star_build import BuildError, run_star_build
from offlake.star_tables import STAR_TABLES
from offlake.star_verify import run_star_verify
from offlake.verify import run_verify
from offsim.lifecycle import redeliver, rerun_detection
from offsim.sink import PostgresSink

pytestmark = [pytest.mark.database, pytest.mark.lake]


def read(config, name):
    """A star table, found through Hive."""
    with open_metastore(config.for_star()) as metastore:
        [folder] = metastore.locations(name)
    fs = files(config)
    [file] = fs.ls(folder.removeprefix(config.lake_fs), detail=False)
    return pq.read_table(fs.open(file))


def test_a_build_needs_a_load(lake):
    config, _ = lake
    with pytest.raises(BuildError, match="run `make lake-load` first"):
        run_star_build(config, quiet)


def test_a_build_holds_every_action_and_leaves_raw_alone(lake):
    config, conn = lake
    loaded = run_load(config, quiet)
    fs = files(config)
    raw_files = fs.find(config.lake_root)

    first, second = run_star_build(config, quiet), run_star_build(config, quiet)
    assert first.raw_run_id == second.raw_run_id == loaded.run_id
    assert fs.find(config.lake_root) == raw_files
    stored = fs.find(config.star_root)
    assert len(stored) == len(STAR_TABLES) and all(second.run_id in f for f in stored)

    fact = read(config, "fact_off_ball_action")
    expected = conn.execute("""
        SELECT a.off_ball_action_id, m.home_team_name, m.away_team_name, s.team_side,
               s.shirt_number, a.start_frame_id IS NULL
        FROM tracking.off_ball_action a
        JOIN tracking.match m USING (match_id)
        LEFT JOIN tracking.match_squad s USING (match_id, player_id)
        ORDER BY a.off_ball_action_id""").fetchall()
    assert expected
    assert [(r["off_ball_action_id"], r["team_name"], r["shirt_number"], r["duration_s"] is None)
            for r in fact.to_pylist()] == [
        (action, home if side == "H" else away, shirt, no_frames)
        for action, home, away, side, shirt, no_frames in expected]


def test_a_build_cannot_write_or_delete_outside_its_folder(lake):
    config, _ = lake
    hdfs = Hdfs(config.for_star())
    with pytest.raises(HdfsError, match="outside the lake folder"):
        hdfs.delete(config.lake_root + "/match")


def test_verify_accepts_the_build_and_finds_a_lost_action(lake, monkeypatch, tmp_path, capsys):
    config, _ = lake
    run_load(config, quiet)
    run_star_build(config, quiet)
    monkeypatch.setattr(cli.Config, "from_env", lambda: config)
    fs = files(config)
    stored = fs.find("/lake_test")
    assert cli.main(["star-verify"]) == 0
    assert "the star schema equals the raw tables" in capsys.readouterr().out
    assert fs.find("/lake_test") == stored, "verify wrote or deleted something"

    # Replace the fact table's file by one without its first action.
    [file] = fs.find(config.star_root + "/fact_off_ball_action")
    local = tmp_path / "fact.parquet"
    pq.write_table(read(config, "fact_off_ball_action").slice(1), local)
    Hdfs(config.for_star()).upload(local, file)
    assert any("1 action(s) lost" in problem for problem in run_star_verify(config, quiet))
    assert cli.main(["star-verify"]) == 1


#: The fact table worked out by PostgreSQL itself, from the source tables. It
#: shares nothing with the build or with ``star-verify``, which read the lake.
FACT_IN_POSTGRES = """
    WITH third AS (
        SELECT z.off_ball_action_id, z.pitch_zone_id, f.frame_number,
               count(*) OVER w AS touched, count(f.frame_number) OVER w AS with_a_time
        FROM tracking.off_ball_action_zone z
        JOIN tracking.pitch_zone p USING (pitch_zone_id)
        LEFT JOIN tracking.frame f ON f.frame_id = z.entered_frame_id
        WHERE p.zone_code IN ('DEFENSIVE_THIRD', 'MIDDLE_THIRD', 'FINAL_THIRD')
        WINDOW w AS (PARTITION BY z.off_ball_action_id)),
    starting AS (
        SELECT DISTINCT ON (off_ball_action_id) off_ball_action_id, pitch_zone_id
        FROM third WHERE touched = 1 OR with_a_time = touched
        ORDER BY off_ball_action_id, frame_number, pitch_zone_id)
    SELECT a.off_ball_action_id, a.match_id, a.player_id, a.off_ball_action_type_id,
           coalesce(s.pitch_zone_id, -1) AS primary_zone_id,
           to_char(m.kickoff_at AT TIME ZONE 'UTC', 'YYYYMMDD')::int AS date_key,
           q.team_side, CASE q.team_side WHEN 'H' THEN m.home_team_name
                                         WHEN 'A' THEN m.away_team_name END AS team_name,
           q.shirt_number, q.is_starter, q.is_goalkeeper,
           a.detection_method, a.detection_model_version, a.detection_confidence,
           a.led_to_hudl_instance_id::text AS led_to_hudl_instance_id,
           b.period, b.period_clock_ms AS start_clock_ms,
           round((e.frame_number - b.frame_number)::numeric / c.frames_per_second, 3) AS duration_s
    FROM tracking.off_ball_action a
    JOIN tracking.match m USING (match_id)
    LEFT JOIN tracking.match_squad q USING (match_id, player_id)
    LEFT JOIN starting s USING (off_ball_action_id)
    LEFT JOIN tracking.frame b ON b.frame_id = a.start_frame_id
    LEFT JOIN tracking.frame e ON e.frame_id = a.end_frame_id
    LEFT JOIN tracking.capture c ON c.capture_id = b.capture_id
    ORDER BY a.off_ball_action_id"""


def test_the_star_follows_a_redelivery_and_a_model_rerun(lake, world):
    """The whole life of the data: load, build, change the source, load, build, verify."""
    config, conn = lake

    def fact():
        return read(config, "fact_off_ball_action").to_pylist()

    def in_postgres():
        cursor = conn.execute(FACT_IN_POSTGRES)
        names = [column.name for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor]

    run_load(config, quiet)
    run_star_build(config, quiet)
    before = fact()
    assert before == in_postgres()

    sink, match = PostgresSink(conn), world.matches[0]
    assert redeliver(sink, world, match) > 1
    deleted, inserted = rerun_detection(sink, world, match, "offsim-detect-2.0")
    assert deleted > 0 and inserted > 0

    # Until the next build the star is old, and verify says so.
    loaded = run_load(config, quiet)
    assert fact() == before
    assert any(problem.startswith("actions:") for problem in run_star_verify(config, quiet))

    built = run_star_build(config, quiet)
    assert built.raw_run_id == loaded.run_id
    assert run_verify(config, quiet) == []
    assert run_star_verify(config, quiet) == []
    after = fact()
    assert after == in_postgres()
    assert len(after) == len(before) - deleted + inserted

    # The re-run replaced the model's actions of that match, and nothing else.
    def replaced(row):
        return row["match_id"] == match.match_id and row["detection_method"] == "model"

    assert [r for r in after if not replaced(r)] == [r for r in before if not replaced(r)]
    assert {r["detection_model_version"] for r in after if replaced(r)} == {"offsim-detect-2.0"}
    assert not ({r["off_ball_action_id"] for r in before if replaced(r)}
                & {r["off_ball_action_id"] for r in after})
