"""Settings come from the environment, and unsafe ones are refused."""

import pytest

from offlake.config import Config, ConfigError


def test_defaults_reach_the_published_ports():
    config = Config.from_env({})
    assert (config.postgres_host, config.postgres_port) == ("127.0.0.1", 55432)
    assert config.source_database == "offball_sim"
    assert config.data_proxy == "datanode:9864=127.0.0.1:9864"


def test_environment_wins():
    config = Config.from_env({"HDFS_NAMENODE_HOST": "namenode", "HDFS_DATA_PROXY": "",
                              "ETL_BATCH_ROWS": "10", "LAKE_ROOT": "/lake_test/raw/"})
    assert (config.namenode_host, config.data_proxy, config.batch_rows) == ("namenode", "", 10)
    assert config.lake_root == "/lake_test/raw"


def test_the_star_schema_has_its_own_folder_and_database():
    config = Config.from_env({})
    assert (config.star_root, config.star_database) == ("/lake/star/tracking", "star_tracking")
    config = Config.from_env({"STAR_ROOT": "/lake_test/star/", "STAR_HIVE_DATABASE": "star_test"})
    assert (config.star_root, config.star_database) == ("/lake_test/star", "star_test")


@pytest.mark.parametrize("env", [
    {"STAR_ROOT": "/lake/raw/tracking"}, {"STAR_ROOT": "/lake/raw"},
    {"STAR_ROOT": "/lake/raw/tracking/star"}, {"STAR_HIVE_DATABASE": "raw_tracking"},
])
def test_the_star_schema_cannot_share_with_the_raw_tables(env):
    with pytest.raises(ConfigError, match=next(iter(env))):
        Config.from_env(env)


def test_a_folder_with_a_similar_name_is_not_shared():
    assert Config.from_env({"STAR_ROOT": "/lake/raw/tracking_star"})


def test_password_is_not_printed():
    assert "s3cret" not in repr(Config.from_env({"POSTGRES_PASSWORD": "s3cret"}))


@pytest.mark.parametrize("env", [
    {"LAKE_ROOT": "/"}, {"LAKE_ROOT": ""}, {"LAKE_ROOT": "/lake"}, {"LAKE_ROOT": "lake/raw"},
    {"LAKE_ROOT": "/lake/../other"}, {"HIVE_DATABASE": "raw-tracking"},
    {"STAR_ROOT": "/"}, {"STAR_ROOT": "/lake"}, {"STAR_HIVE_DATABASE": "star-tracking"},
    {"ETL_BATCH_ROWS": "0"}, {"ETL_BATCH_ROWS": "-5"}, {"POSTGRES_PORT": "abc"},
    {"HDFS_DATA_PROXY": "datanode:9864"},
])
def test_unusable_settings_are_refused_by_name(env):
    with pytest.raises(ConfigError, match=next(iter(env))):
        Config.from_env(env)
