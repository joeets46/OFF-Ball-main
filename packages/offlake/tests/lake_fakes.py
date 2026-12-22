"""Stand-ins for the services, so the load can be tested without containers."""

from __future__ import annotations

import copy
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pymetastore.hive_metastore.ttypes import (
    AlreadyExistsException, Database, GetTableResult, NoSuchObjectException)

from offlake.hdfs import HdfsError
from offlake.source import Column, to_batch
from offlake.tables import TABLES
from offlake.typemap import lake_type

import pyarrow as pa


class FakeClient:
    """The metastore calls offlake uses, kept in memory. Copies in and out, like a network."""

    def __init__(self):
        self.databases = {"default": Database(name="default", locationUri="hdfs://nn/warehouse")}
        self.tables, self.parts, self.calls = {}, {}, []
        self.fail_on = None

    def _call(self, name, table=None):
        self.calls.append(name if table is None else f"{name} {table}")
        if self.fail_on in (name, f"{name} {table}"):
            raise ConnectionError(f"{name} failed")

    def get_all_databases(self):
        return list(self.databases)

    def get_database(self, name):
        return copy.deepcopy(self.databases[name])

    def create_database(self, database):
        self._call("create_database")
        self.databases[database.name] = copy.deepcopy(database)

    def get_table_req(self, request):
        if request.tblName not in self.tables:
            raise NoSuchObjectException("no table")
        return GetTableResult(table=copy.deepcopy(self.tables[request.tblName]))

    def create_table(self, table):
        self._call("create_table", table.tableName)
        if table.tableName in self.tables:
            raise AlreadyExistsException("exists")
        self.tables[table.tableName] = copy.deepcopy(table)
        self.parts[table.tableName] = {}

    def alter_table(self, database, name, table):
        self._call("alter_table", name)
        self.tables[name] = copy.deepcopy(table)

    def get_partitions(self, database, name, limit):
        assert limit == -1, "a limit would hide partitions"
        return copy.deepcopy(list(self.parts[name].values()))

    def alter_partitions(self, database, name, parts):
        self._call("alter_partitions", name)
        for p in parts:
            assert p.values[0] in self.parts[name]
            self.parts[name][p.values[0]] = copy.deepcopy(p)

    def add_partitions_req(self, request):
        self._call("add_partitions", request.tblName)
        for p in request.parts:
            assert p.values[0] not in self.parts[request.tblName]
            self.parts[request.tblName][p.values[0]] = copy.deepcopy(p)

    def drop_partitions_req(self, request):
        self._call("drop_partitions", request.tblName)
        assert request.deleteData is False
        for name in request.parts.names:
            del self.parts[request.tblName][name.split("=")[1]]


class LocalHdfs:
    """HDFS as a folder on disk."""

    def __init__(self, base: Path):
        self.base, self.uploads, self.fail_after = base, 0, None

    def path(self, path: str) -> Path:
        return self.base / path.lstrip("/")

    def upload(self, local, path):
        if self.uploads == self.fail_after:
            raise HdfsError("HDFS went away")
        self.uploads += 1
        self.path(path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(local, self.path(path))

    def folders(self, path):
        folder = self.path(path)
        return sorted(p.name for p in folder.iterdir() if p.is_dir()) if folder.exists() else []

    def files(self, path):
        folder = self.path(path)
        return sorted(p.name for p in folder.iterdir() if p.is_file()) if folder.exists() else []

    def open(self, path):
        return self.path(path).open("rb")

    def is_empty(self, path):
        return not any(self.path(path).iterdir())

    def delete(self, path):
        shutil.rmtree(self.path(path))


class FakeSource:
    """Every table has its key columns and a text; ``rows[table][partition]`` lists the ids.

    One id fills all key columns of its row, and the text is ``text`` plus the id.
    """

    def __init__(self):
        self.moment = datetime(2026, 12, 22, 10, 0, 0, 123456, tzinfo=timezone.utc)
        self.rows = {t.name: {None: [1, 2, 3]} if t.partition is None else {7: [1, 2], 8: [3]}
                     for t in TABLES}
        self.lost_in_join = {}
        self.text = "u"

    def later(self):
        self.moment += timedelta(minutes=1)
        return self

    def snapshot(self):
        return self.moment, 4242

    def columns(self, table):
        return (*(Column(k, lake_type("bigint")) for k in table.key),
                Column("code", lake_type("uuid")))

    def arrow_schema(self, table):
        return pa.schema([(c.name, c.type.arrow) for c in self.columns(table)])

    def partition_values(self, table):
        return sorted(self.rows[table.name])

    def count(self, table):
        return (sum(map(len, self.rows[table.name].values()))
                + self.lost_in_join.get(table.name, 0))

    def read(self, table, value=None):
        ids = self.rows[table.name][value]
        for i in range(0, len(ids), 2):
            yield to_batch([(*[n] * len(table.key), f"{self.text}{n}") for n in ids[i:i + 2]],
                           self.arrow_schema(table))
