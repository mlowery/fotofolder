from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from fotofolder.db import connect


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db = tmp_path / "manifest.sqlite"
    connection = connect(db)
    try:
        yield connection
    finally:
        connection.close()
