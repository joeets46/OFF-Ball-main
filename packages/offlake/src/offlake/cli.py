"""The ``offlake`` command.

    offlake load         replace the lake tables with what PostgreSQL holds now
    offlake verify       compare the lake with PostgreSQL, row by row
    offlake star-build   build the star schema from the lake tables
    offlake star-verify  compare the star schema with the lake tables

All settings come from environment variables; see ``config``.
"""

from __future__ import annotations

import argparse
import sys

from .config import Config, ConfigError
from .hdfs import HdfsError
from .load import LoadError, run_load
from .metastore import MetastoreError
from .source import SourceError
from .star_build import BuildError, run_star_build
from .star_verify import run_star_verify
from .typemap import UnmappedType
from .verify import run_verify

#: Errors whose message is enough. Anything else keeps its traceback.
_EXPECTED = (ConfigError, SourceError, HdfsError, MetastoreError, LoadError, UnmappedType,
             BuildError)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="offlake", description="Copy the tracking tables to Parquet on HDFS and Hive.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("load", help="replace the lake tables with what PostgreSQL holds now")
    commands.add_parser("verify", help="compare the lake with PostgreSQL, row by row")
    commands.add_parser("star-build", help="build the star schema from the lake tables")
    commands.add_parser("star-verify", help="compare the star schema with the lake tables")
    args = parser.parse_args(argv)
    try:
        config = Config.from_env()
        if args.command == "load":
            run_load(config)
            return 0
        if args.command == "star-build":
            run_star_build(config)
            return 0
        verify = run_star_verify if args.command == "star-verify" else run_verify
        return 1 if verify(config) else 0
    except _EXPECTED as exc:
        print(f"offlake {args.command}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
