"""The test database that the tests with real services share.

Everything has a test name: never ``offball_sim``, ``/lake`` or ``raw_tracking``.
"""

from __future__ import annotations

import dataclasses
from urllib.parse import urlsplit

import psycopg
import pytest
from lake_services import remove

from offlake.config import Config
from offlake.hdfs import Hdfs, HdfsError
from offlake.metastore import MetastoreError, open_metastore
from offlake.source import SourceError, open_source
from offsim.backfill import backfill, reset_database
from offsim.config import PROFILES, database_url
from offsim.scenarios import DEFAULT_SCENARIOS
from offsim.sink import PostgresSink
from offsim.world import build_world

TEST_DATABASE = "offball_sim_lake_test"
TINY = dataclasses.replace(PROFILES["small"], name="tiny", period_minutes=0.2)


@pytest.fixture(scope="session")
def world():
    return build_world(TINY, 7, DEFAULT_SCENARIOS)


@pytest.fixture(scope="module")
def db(world):
    """A freshly filled test database: its settings, and a connection that may write."""
    try:
        psycopg.connect(database_url("postgres"), connect_timeout=3).close()
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL not reachable ({exc.__class__.__name__})")
    url = database_url(TEST_DATABASE)
    reset_database(url)
    parts = urlsplit(url)
    config = Config.from_env({
        "POSTGRES_HOST": parts.hostname, "POSTGRES_PORT": str(parts.port),
        "POSTGRES_USER": parts.username, "POSTGRES_PASSWORD": parts.password,
        "ETL_SOURCE_DATABASE": TEST_DATABASE, "ETL_BATCH_ROWS": "1000",
        "LAKE_ROOT": "/lake_test/raw/tracking", "HIVE_DATABASE": "raw_tracking_test",
        "STAR_ROOT": "/lake_test/star/tracking", "STAR_HIVE_DATABASE": "star_tracking_test"})
    with psycopg.connect(url, autocommit=True) as conn:
        # Only possible here, while the tables are still empty.
        with pytest.raises(SourceError, match="no matches"), open_source(config):
            pass
        backfill(world, PostgresSink(conn), log=lambda _: None)
        yield config, conn
    with psycopg.connect(database_url("postgres"), autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{TEST_DATABASE}" WITH (FORCE)')


@pytest.fixture(scope="module")
def lake(db):
    """The test database, and an empty lake that is removed at the end."""
    config, conn = db
    assert (config.lake_root, config.hive_database, config.star_root, config.star_database) == (
        "/lake_test/raw/tracking", "raw_tracking_test",
        "/lake_test/star/tracking", "star_tracking_test")
    try:
        Hdfs(config).check()
        with open_metastore(config):
            pass
    except (HdfsError, MetastoreError) as exc:
        pytest.skip(str(exc))
    remove(config)  # what an interrupted test run left behind
    yield config, conn
    remove(config)
