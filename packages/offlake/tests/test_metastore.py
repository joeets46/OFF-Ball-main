"""Creating and switching Hive tables, against an in-memory metastore."""

import pytest
from lake_fakes import FakeClient
from pymetastore.hive_metastore.ttypes import Database

from offlake.config import Config
from offlake.metastore import (
    Changes, Files, Metastore, MetastoreError, TableVersion, changes, open_metastore)

ROOT = "hdfs://nn/lake/raw/tracking"
COLUMNS = (("id", "bigint"), ("x", "decimal(7,2)"))


def _small(run):
    return TableVersion("match", COLUMNS, f"{ROOT}/match/{run}", {"offlake.run_id": run})


def _split(run, *values):
    return TableVersion("frame", COLUMNS, f"{ROOT}/frame", {"offlake.run_id": run},
                        "part_capture_id",
                        {v: Files(f"{ROOT}/frame/part_capture_id={v}/{run}", 5) for v in values})


@pytest.fixture
def client():
    return FakeClient()


@pytest.fixture
def metastore(client):
    return Metastore(client, "raw_tracking")


def test_changes_add_switch_and_drop():
    current = {1: "a/old", 2: "b/same", 3: "c/old"}
    wanted = {1: Files("a/new", 1), 2: Files("b/same", 1), 4: Files("d/new", 1)}
    assert changes(current, wanted) == Changes(add=[4], switch=[1], drop=[3])
    assert changes({}, {}) == Changes([], [], [])


def test_a_new_table_is_external_parquet_with_the_mapped_columns(client, metastore):
    metastore.publish(_small("r1"))
    table = client.tables["match"]
    assert (table.tableType, table.parameters["EXTERNAL"]) == ("EXTERNAL_TABLE", "TRUE")
    assert [(c.name, c.type) for c in table.sd.cols] == list(COLUMNS)
    assert "Parquet" in table.sd.inputFormat and "Parquet" in table.sd.serdeInfo.serializationLib
    assert metastore.locations("match") == {f"{ROOT}/match/r1"}


def test_a_small_table_switches_in_one_call(client, metastore):
    metastore.publish(_small("r1"))
    client.calls.clear()
    metastore.publish(_small("r2"))
    assert client.calls == ["alter_table match"]
    assert metastore.locations("match") == {f"{ROOT}/match/r2"}
    assert client.tables["match"].parameters["offlake.run_id"] == "r2"


def test_partitions_follow_the_new_version(client, metastore):
    metastore.publish(_split("r1", 1, 2))
    assert metastore.publish(_split("r2", 2, 3)) == Changes(add=[3], switch=[2], drop=[1])
    assert metastore.partitions("frame") == {
        2: f"{ROOT}/frame/part_capture_id=2/r2", 3: f"{ROOT}/frame/part_capture_id=3/r2"}
    assert client.parts["frame"]["2"].parameters == {"offlake.row_count": "5"}


def test_properties_change_last(client, metastore):
    # Phase 2 trusts them, so they must not describe a half-published load.
    metastore.publish(_split("r1", 1))
    client.fail_on = "add_partitions"
    with pytest.raises(ConnectionError):
        metastore.publish(_split("r2", 1, 2))
    assert client.tables["frame"].parameters["offlake.run_id"] == "r1"


def test_other_table_properties_are_kept(client, metastore):
    metastore.publish(_small("r1"))
    client.tables["match"].parameters["comment"] = "by hand"
    metastore.publish(_small("r2"))
    assert client.tables["match"].parameters["comment"] == "by hand"


def test_a_table_with_other_partition_columns_is_not_overwritten(client, metastore):
    metastore.publish(TableVersion("frame", COLUMNS, f"{ROOT}/frame/r1", {}))
    with pytest.raises(MetastoreError, match="other partition"):
        metastore.publish(_split("r2", 1))


def test_an_unknown_table_uses_no_files(metastore):
    assert metastore.locations("nothing") == set()


def test_the_database_is_created_once(client, metastore):
    metastore.ensure_database(ROOT)
    metastore.ensure_database(ROOT)
    assert client.calls == ["create_database"]


def test_the_database_keeps_its_folder(client, metastore):
    metastore.ensure_database(ROOT)
    with pytest.raises(MetastoreError, match="belongs to"):
        metastore.ensure_database("hdfs://nn/lake/other/tracking")


@pytest.mark.parametrize("theirs", [ROOT, "hdfs://nn/lake/raw", ROOT + "/frame"])
def test_two_databases_never_share_a_folder(client, metastore, theirs):
    client.databases["theirs"] = Database(name="theirs", locationUri=theirs)
    with pytest.raises(MetastoreError, match="already used by Hive database theirs"):
        metastore.ensure_database(ROOT)


def test_a_similar_folder_name_is_not_shared(client, metastore):
    client.databases["theirs"] = Database(name="theirs", locationUri=ROOT + "_test")
    metastore.ensure_database(ROOT)


def test_when_it_is_down_the_message_says_how_to_start_it():
    config = Config.from_env({"HIVE_METASTORE_PORT": "9"})
    with pytest.raises(MetastoreError, match="make lake-up"), open_metastore(config):
        pass
