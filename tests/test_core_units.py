from __future__ import annotations

import datetime as dt
from pathlib import Path

from fotofolder.core import classify, parse_datetime, plan, safe_stem, scan

from helpers import scan_and_hash, write_file


def test_classify_and_safe_stem() -> None:
    assert classify(".jpg") == "media"
    assert classify(".xmp") == "sidecar"
    assert classify(".txt") == "other"
    assert safe_stem(" Family: Trip / Day 1! ") == "Family-Trip-Day-1"
    assert safe_stem("...") == "unnamed"


def test_parse_datetime_accepts_metadata_and_filename_shapes() -> None:
    assert parse_datetime("2026:04:29 15:30:12") == dt.datetime(2026, 4, 29, 15, 30, 12)
    assert parse_datetime("IMG_20260429_153012") == dt.datetime(2026, 4, 29, 15, 30, 12)
    assert parse_datetime("2026-04-29") == dt.datetime(2026, 4, 29)
    assert parse_datetime("not-a-date") is None


def test_scan_ignores_known_junk(conn, tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_file(source / ".DS_Store", b"junk")
    write_file(source / "._IMG_0001.jpg", b"junk")
    write_file(source / "__MACOSX" / "IMG_0002.jpg", b"junk")
    write_file(source / "IMG_20260429_153012.jpg", b"image")

    result = scan(conn, source)

    assert result["scanned"] == 1
    assert result["skipped"] == 2
    files = conn.execute("SELECT source_relpath FROM files").fetchall()
    assert [row["source_relpath"] for row in files] == ["IMG_20260429_153012.jpg"]


def test_plan_without_hash_records_error(conn, tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_file(source / "IMG_20260429_153012.jpg", b"image")
    scan(conn, source)

    result = plan(conn, tmp_path / "dest")

    assert result["plan_errors"] == 1
    plan_row = conn.execute("SELECT action, warnings, plan_status FROM plan").fetchone()
    assert dict(plan_row) == {"action": "error", "warnings": "missing_hash", "plan_status": "error"}


def test_plan_routes_conflicting_metadata_dates_to_review(conn, tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    write_file(source / "IMG_20260429_153012.jpg", b"image")
    scan_and_hash(conn, source)
    file_id = conn.execute("SELECT id FROM files").fetchone()["id"]
    conn.execute(
        """
        INSERT INTO metadata (file_id, datetime_original, create_date, metadata_status)
        VALUES (?, '2026:04:29 15:30:12', '2025:04:29 15:30:12', 'ok')
        """,
        (file_id,),
    )
    conn.commit()

    result = plan(conn, dest)

    assert result["needs_review"] == 1
    planned = conn.execute("SELECT destination_path, warnings FROM plan").fetchone()
    assert "/_needs_review/conflicting_dates/" in planned["destination_path"]
    assert "conflicting_dates" in planned["warnings"]
