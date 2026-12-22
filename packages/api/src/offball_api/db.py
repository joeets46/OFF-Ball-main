"""Database access: one short read-only connection per request.

No pool on purpose. This is a local API, and a pool would hold connections
that ``offsim backfill --reset`` kills when it drops the database.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import psycopg
from psycopg.rows import dict_row


def connect() -> psycopg.Connection:
    return psycopg.connect(
        host=os.environ.get("POSTGRES_HOST", "127.0.0.1"),
        port=os.environ.get("POSTGRES_PORT", "55432"),
        user=os.environ.get("POSTGRES_USER", "offball"),
        password=os.environ.get("POSTGRES_PASSWORD", "offball"),
        dbname=os.environ.get("API_DATABASE", "offball_sim"),
        connect_timeout=3,
        options="-c default_transaction_read_only=on",
        row_factory=dict_row,
    )


def get_conn() -> Iterator[psycopg.Connection]:
    """FastAPI dependency: a connection that closes with the request."""
    with connect() as conn:
        yield conn
