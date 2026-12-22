"""PostgreSQL types to Arrow (and so Parquet) and Hive types.

Every type is listed. One that is not listed stops the load: a guess would
write a wrong type into every file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import pyarrow as pa


class UnmappedType(TypeError):
    """A PostgreSQL type with no agreed place in the lake."""


@dataclass(frozen=True)
class LakeType:
    #: Decides the Parquet type too: pyarrow writes one for each Arrow type.
    arrow: pa.DataType
    hive: str
    #: Read the column as text, for a type Parquet and Hive do not share.
    as_text: bool = False


_TEXT = LakeType(pa.string(), "string")

_FIXED = {
    "smallint": LakeType(pa.int16(), "smallint"),
    "integer": LakeType(pa.int32(), "int"),
    "bigint": LakeType(pa.int64(), "bigint"),
    "boolean": LakeType(pa.bool_(), "boolean"),
    "text": _TEXT,
    # Hive has no UUID type.
    "uuid": LakeType(pa.string(), "string", as_text=True),
    # PostgreSQL keeps microseconds, so nothing is lost. Hive's TIMESTAMP has
    # no zone: the values in it are UTC.
    "timestamp with time zone": LakeType(pa.timestamp("us", tz="UTC"), "timestamp"),
}

# STRING, not VARCHAR(n): Hive cuts a longer value without an error, and
# PostgreSQL has already enforced the length.
_SIZED_TEXT = re.compile(r"character( varying)?(\(\d+\))?")
_NUMERIC = re.compile(r"numeric\((\d+),(\d+)\)")

#: The largest precision that Hive and a 128-bit decimal both hold.
_MAX_PRECISION = 38


def lake_type(postgres_type: str) -> LakeType:
    """The lake type for a type as ``format_type`` spells it, domains resolved."""
    if postgres_type in _FIXED:
        return _FIXED[postgres_type]
    if _SIZED_TEXT.fullmatch(postgres_type):
        return _TEXT
    if m := _NUMERIC.fullmatch(postgres_type):
        precision, scale = int(m[1]), int(m[2])
        if scale <= precision <= _MAX_PRECISION:
            return LakeType(pa.decimal128(precision, scale), f"decimal({precision},{scale})")
    raise UnmappedType(f"no lake type for PostgreSQL type {postgres_type!r}")
