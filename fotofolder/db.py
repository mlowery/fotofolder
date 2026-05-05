from __future__ import annotations

import sqlite3
from pathlib import Path


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS files (
  id INTEGER PRIMARY KEY,
  source_path TEXT NOT NULL UNIQUE,
  source_relpath TEXT NOT NULL,
  basename TEXT NOT NULL,
  stem TEXT NOT NULL,
  extension TEXT NOT NULL,
  size INTEGER NOT NULL,
  fs_created_at TEXT,
  fs_modified_at TEXT,
  kind TEXT,
  scan_status TEXT NOT NULL DEFAULT 'scanned',
  last_seen_run_id INTEGER,
  changed_run_id INTEGER,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS metadata (
  file_id INTEGER PRIMARY KEY REFERENCES files(id),
  exiftool_json TEXT,
  datetime_original TEXT,
  create_date TEXT,
  media_create_date TEXT,
  quicktime_create_date TEXT,
  offset_time_original TEXT,
  mime_type TEXT,
  file_type TEXT,
  metadata_status TEXT NOT NULL,
  metadata_error TEXT,
  metadata_run_id INTEGER
);

CREATE TABLE IF NOT EXISTS hashes (
  file_id INTEGER PRIMARY KEY REFERENCES files(id),
  algorithm TEXT NOT NULL,
  full_hash TEXT NOT NULL,
  hash_prefix TEXT NOT NULL,
  hash_status TEXT NOT NULL,
  hash_run_id INTEGER,
  hashed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS groups (
  id INTEGER PRIMARY KEY,
  group_type TEXT NOT NULL,
  group_key TEXT NOT NULL,
  confidence TEXT NOT NULL,
  UNIQUE(group_type, group_key)
);

CREATE TABLE IF NOT EXISTS group_members (
  group_id INTEGER NOT NULL REFERENCES groups(id),
  file_id INTEGER NOT NULL REFERENCES files(id),
  role TEXT NOT NULL,
  PRIMARY KEY (group_id, file_id)
);

CREATE TABLE IF NOT EXISTS plan (
  file_id INTEGER PRIMARY KEY REFERENCES files(id),
  action TEXT NOT NULL,
  destination_path TEXT,
  capture_datetime TEXT,
  date_source TEXT,
  date_confidence TEXT,
  duplicate_of_file_id INTEGER REFERENCES files(id),
  warnings TEXT,
  plan_status TEXT NOT NULL,
  plan_run_id INTEGER
);

CREATE TABLE IF NOT EXISTS copy_results (
  file_id INTEGER PRIMARY KEY REFERENCES files(id),
  destination_path TEXT,
  bytes_copied INTEGER,
  copy_status TEXT NOT NULL,
  copy_error TEXT,
  copy_run_id INTEGER,
  copied_at TEXT
);

CREATE TABLE IF NOT EXISTS verify_results (
  file_id INTEGER PRIMARY KEY REFERENCES files(id),
  destination_path TEXT,
  destination_size INTEGER,
  destination_hash TEXT,
  verified INTEGER NOT NULL DEFAULT 0,
  verify_error TEXT,
  verify_run_id INTEGER,
  verified_at TEXT
);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY,
  command TEXT NOT NULL,
  source TEXT,
  dest TEXT,
  reports_path TEXT,
  started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  finished_at TEXT,
  status TEXT NOT NULL DEFAULT 'running'
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()


def _migrate(conn: sqlite3.Connection) -> None:
    columns = {
        "files": {
            "last_seen_run_id": "INTEGER",
            "changed_run_id": "INTEGER",
        },
        "metadata": {"metadata_run_id": "INTEGER"},
        "hashes": {"hash_run_id": "INTEGER"},
        "plan": {"plan_run_id": "INTEGER"},
        "copy_results": {"copy_run_id": "INTEGER"},
        "verify_results": {"verify_run_id": "INTEGER"},
    }
    for table, wanted in columns.items():
        existing = {
            row["name"] if isinstance(row, sqlite3.Row) else row[1]
            for row in conn.execute(f"PRAGMA table_info({table})")
        }
        for name, column_type in wanted.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {column_type}")


def start_run(
    conn: sqlite3.Connection,
    command: str,
    source: str | None = None,
    dest: str | None = None,
    reports_path: str | None = None,
) -> int:
    init_db(conn)
    cursor = conn.execute(
        """
        INSERT INTO runs (command, source, dest, reports_path)
        VALUES (?, ?, ?, ?)
        """,
        (command, source, dest, reports_path),
    )
    conn.commit()
    return int(cursor.lastrowid)


def finish_run(conn: sqlite3.Connection, run_id: int, status: str = "complete") -> None:
    conn.execute(
        "UPDATE runs SET finished_at = CURRENT_TIMESTAMP, status = ? WHERE id = ?",
        (status, run_id),
    )
    conn.commit()
