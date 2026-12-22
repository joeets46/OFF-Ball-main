"""Load and verify against real PostgreSQL, HDFS and Hive Metastore.

    docker compose up -d postgres && make lake-up

Skipped, not failed, when a service is not running. Uses its own database,
HDFS folder and Hive database, and removes them at the end.
"""

import dataclasses

import fsspec
import pyarrow.parquet as pq
import pytest

from offlake import cli
from offlake.hdfs import Hdfs, HdfsError
from offlake.load import run_load
from offlake.metastore import MetastoreError, open_metastore
from offlake.source import SourceError, open_source
from offlake.verify import run_verify
from offsim.lifecycle import redeliver, rerun_detection
from offsim.sink import PostgresSink

pytestmark = [pytest.mark.database, pytest.mark.lake]


def quiet(_):
    pass


def _remove(config):
    fs = _files(config)
    with open_metastore(config) as metastore:
        client = metastore._client
        if config.hive_database in client.get_all_databases():
            for table in client.get_all_tables(config.hive_database):
                client.drop_table(config.hive_database, table, False)
            client.drop_database(config.hive_database, False, False)
    if fs.exists("/lake_test"):
        fs.rm("/lake_test", recursive=True)


def _files(config):
    return fsspec.filesystem("webhdfs", host=config.namenode_host, user="test",
                             port=config.namenode_http_port, data_proxy=config.data_proxy_map())


@pytest.fixture(scope="module")
def lake(db):
    config, conn = db
    assert (config.lake_root, config.hive_database) == ("/lake_test/raw/tracking", "raw_tracking_test")
    try:
        Hdfs(config).check()
        with open_metastore(config):
            pass
    except (HdfsError, MetastoreError) as exc:
        pytest.skip(str(exc))
    _remove(config)  # what an interrupted test run left behind
    yield config, conn
    _remove(config)


def _stored(config) -> list[str]:
    return _files(config).find(config.lake_root)


def test_the_commands_load_and_verify(lake, monkeypatch, capsys):
    config, _ = lake
    for name, value in {
        "POSTGRES_HOST": config.postgres_host, "POSTGRES_PORT": config.postgres_port,
        "POSTGRES_USER": config.postgres_user, "POSTGRES_PASSWORD": config.postgres_password,
        "ETL_SOURCE_DATABASE": config.source_database, "ETL_BATCH_ROWS": config.batch_rows,
        "LAKE_ROOT": config.lake_root, "HIVE_DATABASE": config.hive_database,
    }.items():
        monkeypatch.setenv(name, str(value))
    assert cli.main(["load"]) == 0
    assert cli.main(["verify"]) == 0
    assert "the lake equals the source" in capsys.readouterr().out


@pytest.mark.parametrize("table, key", [("match", "match_id"), ("frame", "frame_id"),
                                        ("off_ball_action", "off_ball_action_id")])
def test_files_hold_the_values_that_psycopg_reads(lake, table, key):
    """Independent of verify, which turns both sides into Arrow with our own code."""
    config, conn = lake
    run_load(config, quiet)
    fs = _files(config)
    with open_metastore(config) as metastore:
        folders = [f.removeprefix(config.lake_fs) for f in metastore.locations(table)]
    rows = [tuple(r.values()) for folder in folders for f in fs.ls(folder, detail=False)
            for r in pq.read_table(fs.open(f)).to_pylist()]
    expected = [tuple(str(v) if v.__class__.__name__ == "UUID" else v for v in row)
                for row in conn.execute(f"SELECT * FROM tracking.{table} ORDER BY {key}")]
    assert sorted(rows, key=lambda r: r[0]) == expected


def test_a_load_follows_redeliveries_and_deleted_actions(lake, world):
    config, conn = lake
    first = run_load(config, quiet)
    with open_metastore(config) as metastore:
        captures = set(metastore.partitions("frame"))

    sink, match = PostgresSink(conn), world.matches[0]
    redeliver(sink, world, match)
    deleted, _ = rerun_detection(sink, world, match, "offsim-detect-1.1")
    assert deleted > 0
    different = {p.split(":")[0] for p in run_verify(config, quiet)}
    assert {"capture", "frame", "player_frame_position", "off_ball_action"} <= different

    second = run_load(config, quiet)
    assert run_verify(config, quiet) == []
    with open_metastore(config) as metastore:
        assert set(metastore.partitions("frame")) > captures
    assert not [f for f in _stored(config) if first.run_id in f]
    assert all(second.run_id in f for f in _stored(config))


def test_an_interrupted_load_leaves_the_lake_as_it_was(lake, monkeypatch):
    config, _ = lake
    before = run_load(config, quiet)
    upload, done = Hdfs.upload, []

    def interrupted(self, local, path):
        if len(done) == 6:
            raise HdfsError("stopped by the test")
        done.append(path)
        upload(self, local, path)

    with monkeypatch.context() as patch:
        patch.setattr(Hdfs, "upload", interrupted)
        with pytest.raises(HdfsError, match="stopped by the test"):
            run_load(config, quiet)
    assert run_verify(config, quiet) == []
    assert [f for f in _stored(config) if before.run_id in f]
    after = run_load(config, quiet)
    assert all(after.run_id in f for f in _stored(config)), "left-over files"


def test_another_hive_database_cannot_take_the_same_folder(lake):
    config, _ = lake
    run_load(config, quiet)
    other = dataclasses.replace(config, hive_database="raw_tracking_test_two")
    with pytest.raises(MetastoreError, match="already used by Hive database raw_tracking_test"):
        run_load(other, quiet)


def test_verify_cannot_run_during_a_load(lake):
    config, _ = lake
    with open_source(config), pytest.raises(SourceError, match="already running"):
        run_verify(config, quiet)
