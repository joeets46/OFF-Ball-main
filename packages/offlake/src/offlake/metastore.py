"""Hive tables: create them, and point them at new files.

Uses the Thrift client that pymetastore ships, not pymetastore's own wrapper:
the wrapper calls ``get_table``, which Hive 4 no longer has.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field

from pymetastore.hive_metastore import ThriftHiveMetastore
from pymetastore.hive_metastore.ttypes import (
    AddPartitionsRequest, Database, DropPartitionsRequest, FieldSchema, GetTableRequest,
    NoSuchObjectException, Partition, RequestPartsSpec, SerDeInfo, StorageDescriptor, Table)
from thrift.protocol import TBinaryProtocol
from thrift.transport import TSocket, TTransport

from .config import Config

_PARQUET = "org.apache.hadoop.hive.ql.io.parquet."
_TIMEOUT_MS = 60_000


class MetastoreError(RuntimeError):
    """The metastore cannot be reached, or holds something unexpected."""


@dataclass(frozen=True)
class Files:
    """Where one partition's files are, and how many rows they hold."""
    location: str
    row_count: int


@dataclass(frozen=True)
class TableVersion:
    """What a Hive table should be once it is published."""
    name: str
    #: Name and Hive type, in source order.
    columns: tuple[tuple[str, str], ...]
    #: The folder of the files, or of the partitions.
    location: str
    properties: Mapping[str, str]
    partition_column: str | None = None
    partitions: Mapping[int, Files] = field(default_factory=dict)


@dataclass(frozen=True)
class Published:
    """What a Hive table is now."""
    columns: tuple[tuple[str, str], ...]
    properties: Mapping[str, str]
    #: The folder of each partition, or of the whole table under None.
    folders: Mapping[int | None, str]


@dataclass(frozen=True)
class Changes:
    add: list[int]
    switch: list[int]
    drop: list[int]


def changes(current: Mapping[int, str], wanted: Mapping[int, Files]) -> Changes:
    """The partitions to add, to point at new files, and to drop."""
    return Changes(
        add=sorted(wanted.keys() - current.keys()),
        switch=sorted(v for v in wanted.keys() & current.keys()
                      if wanted[v].location != current[v]),
        drop=sorted(current.keys() - wanted.keys()))


class Metastore:
    def __init__(self, client, database: str) -> None:
        self._client = client
        self._database = database

    def ensure_database(
            self, location: str,
            description: str = "Unchanged copies of the tracking tables, loaded by offlake") -> None:
        """Create the database, which owns the lake folder ``location``.

        No two databases may share a folder: each load deletes the files that
        its own tables do not use, so it would delete the other's.
        """
        exists = False
        for name in self._client.get_all_databases():
            other = (self._client.get_database(name).locationUri or "").rstrip("/")
            if name == self._database:
                exists = True
                if other != location:
                    raise MetastoreError(f"Hive database {name} belongs to {other}, "
                                         f"not to {location}: check the *_ROOT and "
                                         "*_DATABASE settings")
            elif _overlap(other, location):
                raise MetastoreError(f"{location} is already used by Hive database {name} "
                                     f"({other}): check the *_ROOT and *_DATABASE settings")
        if not exists:
            self._client.create_database(Database(
                name=self._database, locationUri=location, parameters={},
                description=description))

    def publish(self, version: TableVersion) -> Changes:
        """Make the table show ``version``, creating it if needed.

        A table without partitions switches in one call. With partitions it
        takes up to three, so its properties change last: they never describe
        a load that is not completely visible.
        """
        table = self._get(version.name)
        keys = [] if version.partition_column is None else [
            FieldSchema(version.partition_column, "bigint", "")]
        if table is None:
            self._client.create_table(Table(
                dbName=self._database, tableName=version.name, owner="offlake",
                tableType="EXTERNAL_TABLE", partitionKeys=keys,
                sd=_storage(version.columns, version.location), parameters={"EXTERNAL": "TRUE"}))
            table = self._get(version.name)
        elif [k.name for k in table.partitionKeys] != [k.name for k in keys]:
            raise MetastoreError(f"{self._database}.{version.name} exists with other partition "
                                 "columns; drop it in Hive, then load again")
        done = self._sync_partitions(version) if keys else Changes([], [], [])
        table.sd = _storage(version.columns, version.location)
        table.parameters.update(version.properties)
        self._client.alter_table(self._database, version.name, table)
        return done

    def _sync_partitions(self, version: TableVersion) -> Changes:
        def built(values: list[int]) -> list[Partition]:
            return [Partition(
                dbName=self._database, tableName=version.name, values=[str(v)],
                sd=_storage(version.columns, version.partitions[v].location),
                parameters={"offlake.row_count": str(version.partitions[v].row_count)},
            ) for v in values]

        todo = changes(self.partitions(version.name), version.partitions)
        if todo.switch:
            self._client.alter_partitions(self._database, version.name, built(todo.switch))
        if todo.add:
            self._client.add_partitions_req(AddPartitionsRequest(
                dbName=self._database, tblName=version.name, parts=built(todo.add),
                ifNotExists=False, needResult=False))
        if todo.drop:
            names = [f"{version.partition_column}={v}" for v in todo.drop]
            self._client.drop_partitions_req(DropPartitionsRequest(
                dbName=self._database, tblName=version.name, parts=RequestPartsSpec(names=names),
                deleteData=False, ifExists=False, needResult=False))
        return todo

    def partitions(self, table: str) -> dict[int, str]:
        """Each partition value and where its files are."""
        return {int(p.values[0]): p.sd.location
                for p in self._client.get_partitions(self._database, table, -1)}

    def published(self, table: str) -> Published | None:
        """The table as a reader of Hive sees it, or None when there is none."""
        found = self._get(table)
        if found is None:
            return None
        return Published(
            columns=tuple((c.name, c.type) for c in found.sd.cols),
            properties=found.parameters,
            folders=self.partitions(table) if found.partitionKeys else {None: found.sd.location})

    def locations(self, table: str) -> set[str]:
        """Every folder the table reads from. Anything else may be deleted."""
        found = self.published(table)
        return set() if found is None else set(found.folders.values())

    def _get(self, table: str) -> Table | None:
        try:
            return self._client.get_table_req(
                GetTableRequest(dbName=self._database, tblName=table)).table
        except NoSuchObjectException:
            return None


@contextmanager
def open_metastore(config: Config) -> Iterator[Metastore]:
    socket = TSocket.TSocket(config.metastore_host, config.metastore_port)
    socket.setTimeout(_TIMEOUT_MS)
    transport = TTransport.TBufferedTransport(socket)
    try:
        transport.open()
    except TTransport.TTransportException as exc:
        raise MetastoreError(
            f"cannot reach the Hive Metastore on {config.metastore_host}:"
            f"{config.metastore_port}: start it with `make lake-up`") from exc
    try:
        yield Metastore(ThriftHiveMetastore.Client(TBinaryProtocol.TBinaryProtocol(transport)),
                        config.hive_database)
    finally:
        transport.close()


def _overlap(a: str, b: str) -> bool:
    return bool(a) and bool(b) and ((a + "/").startswith(b + "/") or (b + "/").startswith(a + "/"))


def _storage(columns: tuple[tuple[str, str], ...], location: str) -> StorageDescriptor:
    return StorageDescriptor(
        cols=[FieldSchema(name, hive_type, "") for name, hive_type in columns],
        location=location,
        inputFormat=_PARQUET + "MapredParquetInputFormat",
        outputFormat=_PARQUET + "MapredParquetOutputFormat",
        serdeInfo=SerDeInfo(name="", parameters={},
                            serializationLib=_PARQUET + "serde.ParquetHiveSerDe"),
        compressed=False, numBuckets=-1, bucketCols=[], sortCols=[], parameters={})
