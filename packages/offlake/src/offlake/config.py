"""Every host, port and path, read from environment variables.

Nothing here knows about Docker. The defaults are the ports that compose
publishes on 127.0.0.1, so ``uv run`` works with no settings; the compose
service sets the in-cluster names instead.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field


class ConfigError(ValueError):
    """A setting that cannot be used, named in the message."""


@dataclass(frozen=True)
class Config:
    # -- source: PostgreSQL
    postgres_host: str
    postgres_port: int
    postgres_user: str
    postgres_password: str = field(repr=False)
    source_database: str
    #: Rows held in memory at a time, and rows per Parquet row group.
    batch_rows: int

    # -- files: HDFS
    namenode_host: str
    namenode_http_port: int
    #: ``name:port=reachable:port``. WebHDFS redirects to the DataNode by its
    #: in-cluster name, which does not resolve outside Docker. Empty inside it.
    data_proxy: str
    #: The address stored in the Hive tables. Always the in-cluster name, no
    #: matter where this program runs, because it is what other readers use.
    lake_fs: str
    lake_root: str

    # -- tables: Hive Metastore
    metastore_host: str
    metastore_port: int
    hive_database: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Config:
        data_port = _integer(env, "HDFS_DATA_PORT", 9864)
        config = cls(
            postgres_host=env.get("POSTGRES_HOST", "127.0.0.1"),
            postgres_port=_integer(env, "POSTGRES_PORT", 55432),
            postgres_user=env.get("POSTGRES_USER", "offball"),
            postgres_password=env.get("POSTGRES_PASSWORD", "offball"),
            source_database=env.get("ETL_SOURCE_DATABASE", "offball_sim"),
            batch_rows=_integer(env, "ETL_BATCH_ROWS", 50_000),
            namenode_host=env.get("HDFS_NAMENODE_HOST", "127.0.0.1"),
            namenode_http_port=_integer(env, "HDFS_HTTP_PORT", 9870),
            data_proxy=env.get("HDFS_DATA_PROXY", f"datanode:9864=127.0.0.1:{data_port}"),
            lake_fs=env.get("LAKE_FS", "hdfs://namenode:8020").rstrip("/"),
            lake_root=env.get("LAKE_ROOT", "/lake/raw/tracking").rstrip("/"),
            metastore_host=env.get("HIVE_METASTORE_HOST", "127.0.0.1"),
            metastore_port=_integer(env, "HIVE_METASTORE_PORT", 9083),
            hive_database=env.get("HIVE_DATABASE", "raw_tracking"),
        )
        # Old files are deleted under this folder, so "/" or a single level
        # that other data may share is refused.
        if not re.fullmatch(r"(/[A-Za-z0-9_-]+){2,}", config.lake_root):
            raise ConfigError("LAKE_ROOT must be an absolute path at least two folders deep, "
                              f"such as /lake/raw/tracking, not {config.lake_root!r}")
        if not re.fullmatch(r"[a-z][a-z0-9_]*", config.hive_database):
            raise ConfigError("HIVE_DATABASE must be lower-case letters, digits and _, "
                              f"not {config.hive_database!r}")
        config.data_proxy_map()
        return config

    def data_proxy_map(self) -> dict[str, str]:
        if not self.data_proxy:
            return {}
        name, separator, reachable = self.data_proxy.partition("=")
        if not (name and separator and reachable):
            raise ConfigError("HDFS_DATA_PROXY must look like datanode:9864=127.0.0.1:9864, "
                              f"not {self.data_proxy!r}")
        return {name: reachable}


def _integer(env: Mapping[str, str], name: str, default: int) -> int:
    text = env.get(name, str(default))
    if not text.isascii() or not text.isdigit() or int(text) == 0:
        raise ConfigError(f"{name} must be a whole number above 0, not {text!r}")
    return int(text)
