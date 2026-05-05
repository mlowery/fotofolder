from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from fotofolder.core import copy_files, hash_files, plan, report, scan, verify_files
from fotofolder.db import finish_run, start_run

from helpers import rows, scan_and_hash, write_file


class CapturingLogger:
    def __init__(self) -> None:
        self.events = []

    def event(self, phase: str, action: str, **fields: object) -> None:
        self.events.append({"phase": phase, "action": action, **fields})


class CommitCountingConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.commit_count = 0

    def commit(self) -> None:
        self.commit_count += 1
        super().commit()


def test_plan_copy_verify_with_duplicates_and_sidecars(conn, tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    write_file(source / "trip" / "IMG_20260429_153012.jpg", b"image-one")
    write_file(source / "trip" / "IMG_20260429_153012.xmp", b"sidecar")
    write_file(source / "dupe-a" / "20260101_010203.jpg", b"same")
    write_file(source / "dupe-b" / "20260101_010203.jpg", b"same")
    write_file(source / "loose.xmp", b"unmatched")

    scan_result = scan(conn, source)
    assert scan_result["scanned"] == 5
    assert scan_result["scan_errors"] == 0
    assert hash_files(conn)["hashed"] == 5

    result = plan(conn, dest)
    assert result["planned"] == 4
    assert result["skipped_duplicates"] == 1
    assert result["needs_review"] == 1
    assert result["plan_errors"] == 0

    planned = rows(
        conn,
        """
        SELECT f.source_relpath, p.action, p.destination_path, p.warnings
        FROM plan p JOIN files f ON f.id = p.file_id
        ORDER BY f.source_relpath
        """,
    )
    duplicate = [row for row in planned if row["action"] == "skip_duplicate"]
    assert len(duplicate) == 1
    primary = [row for row in planned if row["source_relpath"].endswith(".jpg") and row["action"] == "copy"]
    assert any("/2026/2026-04/2026-04-29/20260429_153012__IMG_20260429_153012__" in row["destination_path"] for row in primary)
    sidecar = [row for row in planned if row["source_relpath"].endswith(".xmp") and "trip/" in row["source_relpath"]][0]
    assert "/2026/2026-04/2026-04-29/20260429_153012__IMG_20260429_153012__" in sidecar["destination_path"]
    loose = [row for row in planned if row["source_relpath"] == "loose.xmp"][0]
    assert "/_needs_review/unmatched_sidecars/" in loose["destination_path"]

    assert copy_files(conn)["copy_errors"] == 0
    verify = verify_files(conn)
    assert verify["verify_errors"] == 0
    assert verify["verified"] == 4

    summary = report(conn, tmp_path / "reports")
    assert summary["total_files_scanned"] == 5
    assert summary["total_exact_duplicates"] == 1
    assert summary["total_unmatched_sidecars"] == 1
    assert Path(summary["report_dir"]).name.endswith("_manual")
    assert (Path(summary["report_dir"]) / "summary.txt").exists()


def test_same_name_different_content_gets_distinct_destinations(conn, tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    write_file(source / "a" / "IMG_20260429_153012.jpg", b"one")
    write_file(source / "b" / "IMG_20260429_153012.jpg", b"two")

    scan_and_hash(conn, source)
    plan(conn, dest)

    destinations = [
        row["destination_path"]
        for row in conn.execute("SELECT destination_path FROM plan ORDER BY destination_path")
    ]
    assert len(destinations) == 2
    assert destinations[0] != destinations[1]


def test_rerun_skips_unchanged_files_and_rehashes_changed_files(conn, tmp_path: Path) -> None:
    source = tmp_path / "source"
    photo = source / "IMG_20260429_153012.jpg"
    write_file(photo, b"one")

    first_scan = scan(conn, source)
    assert first_scan["unchanged_existing"] == 0
    assert hash_files(conn)["hashed"] == 1
    original_hash = conn.execute("SELECT full_hash FROM hashes").fetchone()["full_hash"]

    second_scan = scan(conn, source)
    assert second_scan["unchanged_existing"] == 1
    second_hash = hash_files(conn)
    assert second_hash["hashed"] == 0
    assert second_hash["skipped_already_hashed"] == 1

    time.sleep(0.02)
    write_file(photo, b"two")
    changed_scan = scan(conn, source)
    assert changed_scan["changed_existing"] == 1
    changed_hash = hash_files(conn)
    assert changed_hash["hashed"] == 1
    assert changed_hash["skipped_already_hashed"] == 0
    new_hash = conn.execute("SELECT full_hash FROM hashes").fetchone()["full_hash"]
    assert new_hash != original_hash


def test_scan_commits_in_batches(conn, tmp_path: Path) -> None:
    db = tmp_path / "batched.sqlite"
    batch_conn = sqlite3.connect(db, factory=CommitCountingConnection)
    try:
        source = tmp_path / "source"
        for index in range(101):
            write_file(source / f"IMG_20260429_1530{index:02}.jpg", f"image-{index}".encode())

        result = scan(batch_conn, source)

        assert result["scanned"] == 101
        assert batch_conn.commit_count >= 3
    finally:
        batch_conn.close()


def test_copy_refuses_existing_destination_with_different_content(conn, tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    write_file(source / "IMG_20260429_153012.jpg", b"source-content")
    scan_and_hash(conn, source)
    plan(conn, dest)

    destination = Path(conn.execute("SELECT destination_path FROM plan").fetchone()["destination_path"])
    write_file(destination, b"different-content")

    result = copy_files(conn)

    assert result["copy_errors"] == 1
    copy_result = conn.execute("SELECT copy_status, copy_error FROM copy_results").fetchone()
    assert copy_result["copy_status"] == "error"
    assert "different content" in copy_result["copy_error"]
    assert destination.read_bytes() == b"different-content"


def test_verify_records_missing_destination_error(conn, tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    write_file(source / "IMG_20260429_153012.jpg", b"source-content")
    scan_and_hash(conn, source)
    plan(conn, dest)

    result = verify_files(conn)

    assert result["verify_errors"] == 1
    verify_result = conn.execute("SELECT verified, verify_error FROM verify_results").fetchone()
    assert verify_result["verified"] == 0
    assert verify_result["verify_error"]


def test_copy_workers_use_real_thread_pool(conn, tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    for index in range(6):
        write_file(source / f"IMG_20260429_15301{index}.jpg", f"image-{index}".encode())
    scan_and_hash(conn, source)
    plan(conn, dest)
    logger = CapturingLogger()

    result = copy_files(conn, workers=3, logger=logger)

    assert result["copied"] == 6
    workers = {
        event["worker"]
        for event in logger.events
        if event["phase"] == "copy" and event["action"] == "start_file"
    }
    assert workers
    assert workers <= {"1", "2", "3"}
    assert workers != {"1"} or len(workers) > 1


def test_copy_skips_previously_copied_and_verified_without_hashing(conn, tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    write_file(source / "IMG_20260429_153012.jpg", b"image")
    scan_and_hash(conn, source)
    plan(conn, dest)
    assert copy_files(conn)["copied"] == 1
    assert verify_files(conn)["verified"] == 1

    def fail_hash(path):
        raise AssertionError("copy rerun should not hash already verified destinations")

    monkeypatch.setattr("fotofolder.core.sha256_file", fail_hash)
    logger = CapturingLogger()

    result = copy_files(conn, workers=4, logger=logger)

    assert result["copied"] == 0
    assert result["already_exists"] == 0
    assert result["skipped_already_copied"] == 1
    assert any(
        event["action"] == "skip_already_copied"
        for event in logger.events
    )


def test_verify_workers_use_real_thread_pool(conn, tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    for index in range(6):
        write_file(source / f"IMG_20260429_15301{index}.jpg", f"image-{index}".encode())
    scan_and_hash(conn, source)
    plan(conn, dest)
    copy_files(conn, workers=3)
    logger = CapturingLogger()

    result = verify_files(conn, workers=3, logger=logger)

    assert result["verified"] == 6
    workers = {
        event["worker"]
        for event in logger.events
        if event["phase"] == "verify" and event["action"] == "start_file"
    }
    assert workers
    assert workers <= {"1", "2", "3"}
    assert workers != {"1"} or len(workers) > 1


def test_verify_skip_requires_matching_destination_and_hash(conn, tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    write_file(source / "IMG_20260429_153012.jpg", b"image")
    scan_and_hash(conn, source)
    plan(conn, dest)
    copy_files(conn)
    verify_files(conn)
    conn.execute("UPDATE verify_results SET destination_hash = 'stale'")
    conn.commit()

    result = verify_files(conn)

    assert result["verified"] == 1
    assert result["skipped_already_verified"] == 0


def test_report_uses_timestamped_run_dir_and_separates_delta_from_totals(conn, tmp_path: Path) -> None:
    source_a = tmp_path / "source-a"
    source_b = tmp_path / "source-b"
    dest = tmp_path / "dest"
    reports = tmp_path / "reports"
    write_file(source_a / "IMG_20260429_153012.jpg", b"a")
    write_file(source_b / "IMG_20260430_153012.jpg", b"b")

    run_a = start_run(conn, "run", source=str(source_a), dest=str(dest), reports_path=str(reports))
    scan(conn, source_a, run_id=run_a)
    hash_files(conn, run_id=run_a)
    plan(conn, dest, run_id=run_a)
    copy_files(conn, run_id=run_a)
    verify_files(conn, run_id=run_a)
    finish_run(conn, run_a)

    run_b = start_run(conn, "run", source=str(source_b), dest=str(dest), reports_path=str(reports))
    scan(conn, source_b, run_id=run_b)
    hash_files(conn, run_id=run_b)
    plan(conn, dest, run_id=run_b)
    copy_files(conn, run_id=run_b)
    verify_files(conn, run_id=run_b)
    summary = report(conn, reports, run_id=run_b)
    finish_run(conn, run_b)

    report_dir = Path(summary["report_dir"])
    assert report_dir.parent == reports
    assert report_dir.name.endswith(f"_run-{run_b}")
    assert summary["delta_files_seen"] == 1
    assert summary["delta_files_copied"] == 1
    assert summary["total_files_scanned"] == 2
    assert (report_dir / "copy_plan_delta.jsonl").exists()
    assert (report_dir / "copy_plan_total.jsonl").exists()
    assert len((report_dir / "copy_plan_delta.jsonl").read_text().splitlines()) == 1
    assert len((report_dir / "copy_plan_total.jsonl").read_text().splitlines()) == 2
    text = (report_dir / "summary.txt").read_text()
    assert "[delta]" in text
    assert "[totals]" in text


def test_duplicate_detection_spans_multiple_runs_to_same_destination(conn, tmp_path: Path) -> None:
    source_a = tmp_path / "source-a"
    source_b = tmp_path / "source-b"
    dest = tmp_path / "dest"
    write_file(source_a / "IMG_20260429_153012.jpg", b"same-content")
    write_file(source_b / "Other_20260429_153012.jpg", b"same-content")

    run_a = start_run(conn, "run", source=str(source_a), dest=str(dest))
    scan(conn, source_a, run_id=run_a)
    hash_files(conn, run_id=run_a)
    plan(conn, dest, run_id=run_a)
    finish_run(conn, run_a)

    run_b = start_run(conn, "run", source=str(source_b), dest=str(dest))
    scan(conn, source_b, run_id=run_b)
    hash_files(conn, run_id=run_b)
    result = plan(conn, dest, run_id=run_b)
    finish_run(conn, run_b)

    assert result["skipped_duplicates"] == 1
    duplicate = conn.execute(
        """
        SELECT p.action, p.duplicate_of_file_id
        FROM plan p JOIN files f ON f.id = p.file_id
        WHERE f.source_path LIKE ?
        """,
        (f"%{source_b.name}%",),
    ).fetchone()
    assert duplicate["action"] == "skip_duplicate"
    assert duplicate["duplicate_of_file_id"] is not None
