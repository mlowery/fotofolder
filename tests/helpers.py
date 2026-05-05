from __future__ import annotations

import sqlite3
from pathlib import Path

from fotofolder.core import hash_files, scan


def write_file(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def rows(conn: sqlite3.Connection, sql: str) -> list[dict]:
    return [dict(row) for row in conn.execute(sql).fetchall()]


def scan_and_hash(conn: sqlite3.Connection, source: Path) -> None:
    scan(conn, source)
    hash_files(conn)
