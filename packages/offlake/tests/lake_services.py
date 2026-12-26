"""Helpers for the tests that use the real HDFS and Hive Metastore."""

from __future__ import annotations

import fsspec

from offlake.metastore import open_metastore


def quiet(_):
    pass


def files(config):
    return fsspec.filesystem("webhdfs", host=config.namenode_host, user="test",
                             port=config.namenode_http_port, data_proxy=config.data_proxy_map())


def remove(config):
    """Drop the two test Hive databases and the test folder."""
    assert config.hive_database.endswith("_test") and config.star_database.endswith("_test")
    fs = files(config)
    with open_metastore(config) as metastore:
        client = metastore._client
        for database in (config.hive_database, config.star_database):
            if database in client.get_all_databases():
                for table in client.get_all_tables(database):
                    client.drop_table(database, table, False)
                client.drop_database(database, False, False)
    if fs.exists("/lake_test"):
        fs.rm("/lake_test", recursive=True)
