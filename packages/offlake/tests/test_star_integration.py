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
