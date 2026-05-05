from __future__ import annotations

import concurrent.futures
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Iterable

from .db import init_db
from .progress import ProgressLogger, phase_timer

MEDIA_EXTENSIONS = {
    ".3gp", ".avi", ".cr2", ".cr3", ".dng", ".gif", ".heic", ".heif", ".jpeg",
    ".jpg", ".m4v", ".mov", ".mp4", ".mts", ".nef", ".orf", ".png", ".raf",
    ".raw", ".rw2", ".tif", ".tiff", ".webp",
}
SIDECAR_EXTENSIONS = {".xmp", ".aae", ".json", ".dop", ".pp3", ".cos", ".on1"}
JUNK_NAMES = {".DS_Store", "Thumbs.db"}
JUNK_DIRS = {"__MACOSX"}
COMMIT_EVERY = 100


def utc_iso_from_timestamp(value: float | None) -> str | None:
    if value is None:
        return None
    return dt.datetime.fromtimestamp(value, tz=dt.timezone.utc).isoformat()


def classify(ext: str) -> str:
    if ext in MEDIA_EXTENSIONS:
        return "media"
    if ext in SIDECAR_EXTENSIONS:
        return "sidecar"
    return "other"


def _walk_source_files(source_path: Path) -> tuple[list[Path], int]:
    paths: list[Path] = []
    skipped = 0
    for root, dirs, files in os.walk(source_path):
        dirs[:] = [d for d in dirs if d not in JUNK_DIRS and not d.startswith("._")]
        for name in sorted(files):
            if name in JUNK_NAMES or name.startswith("._"):
                skipped += 1
                continue
            paths.append(Path(root) / name)
    return paths, skipped


def _commit_every(conn: sqlite3.Connection, processed: int, committed_through: int) -> int:
    if processed - committed_through >= COMMIT_EVERY:
        conn.commit()
        return processed
    return committed_through


def _invalidate_derived_records(conn: sqlite3.Connection, file_id: int) -> None:
    conn.execute("DELETE FROM hashes WHERE file_id = ?", (file_id,))
    conn.execute("DELETE FROM metadata WHERE file_id = ?", (file_id,))
    conn.execute("DELETE FROM copy_results WHERE file_id = ?", (file_id,))
    conn.execute("DELETE FROM verify_results WHERE file_id = ?", (file_id,))


def scan(conn: sqlite3.Connection, source: str | Path, logger: ProgressLogger | None = None, run_id: int | None = None) -> dict[str, int]:
    with phase_timer(logger, "scan", source=source):
        init_db(conn)
        source_path = Path(source).expanduser().resolve()
        paths, skipped = _walk_source_files(source_path)
        total = len(paths)
        if logger:
            logger.event("scan", "discovered", files_found=total, skipped_junk_files=skipped)
        count = errors = updated = unchanged = changed = 0
        committed_through = 0
        for index, path in enumerate(paths, start=1):
            started = time.perf_counter()
            remaining = total - index
            try:
                stat = path.stat()
            except OSError as exc:
                if logger:
                    logger.event("scan", "error", source_path=str(path), error=exc, remaining_files=remaining, duration_s=f"{time.perf_counter() - started:.3f}")
                errors += 1
                continue
            rel = path.relative_to(source_path)
            ext = path.suffix.lower()
            resolved = str(path.resolve())
            fs_created_at = utc_iso_from_timestamp(getattr(stat, "st_birthtime", stat.st_ctime))
            fs_modified_at = utc_iso_from_timestamp(stat.st_mtime)
            existing = conn.execute(
                "SELECT id, size, fs_modified_at FROM files WHERE source_path = ?",
                (resolved,),
            ).fetchone()
            unchanged_existing = (
                existing is not None
                and existing["size"] == stat.st_size
                and existing["fs_modified_at"] == fs_modified_at
            )
            if unchanged_existing:
                unchanged += 1
            elif existing is not None:
                changed += 1
                _invalidate_derived_records(conn, existing["id"])
                if logger:
                    logger.event("scan", "invalidated_cached_work", source_path=resolved, reason="source_changed")
            if not unchanged_existing:
                conn.execute(
                    """
                    INSERT INTO files (
                      source_path, source_relpath, basename, stem, extension, size,
                      fs_created_at, fs_modified_at, kind, scan_status, last_seen_run_id,
                      changed_run_id, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'scanned', ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(source_path) DO UPDATE SET
                      source_relpath=excluded.source_relpath,
                      basename=excluded.basename,
                      stem=excluded.stem,
                      extension=excluded.extension,
                      size=excluded.size,
                      fs_created_at=excluded.fs_created_at,
                      fs_modified_at=excluded.fs_modified_at,
                      kind=excluded.kind,
                      scan_status='scanned',
                      last_seen_run_id=excluded.last_seen_run_id,
                      changed_run_id=excluded.changed_run_id,
                      updated_at=CURRENT_TIMESTAMP
                    """,
                    (
                        resolved,
                        rel.as_posix(),
                        path.name,
                        path.stem,
                        ext,
                        stat.st_size,
                        fs_created_at,
                        fs_modified_at,
                        classify(ext),
                        run_id,
                        run_id,
                    ),
                )
            elif run_id is not None:
                conn.execute(
                    "UPDATE files SET last_seen_run_id = ? WHERE id = ?",
                    (run_id, existing["id"]),
                )
            count += 1
            updated += int(existing is not None)
            if logger:
                action = "source_added"
                if unchanged_existing:
                    action = "source_unchanged"
                elif existing is not None:
                    action = "source_changed"
                logger.event(
                    "scan",
                    action,
                    source_path=str(path),
                    relative_path=rel.as_posix(),
                    kind=classify(ext),
                    size=stat.st_size,
                    remaining_files=remaining,
                    duration_s=f"{time.perf_counter() - started:.3f}",
                )
            committed_through = _commit_every(conn, count, committed_through)
        conn.commit()
        return {
            "scanned": count,
            "updated_existing": updated,
            "unchanged_existing": unchanged,
            "changed_existing": changed,
            "skipped": skipped,
            "scan_errors": errors,
        }


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _worker_number() -> str:
    name = threading.current_thread().name
    match = re.search(r"_(\d+)$", name)
    if match:
        return str(int(match.group(1)) + 1)
    return name


def _hash_one(file_id: int, path: str, logger: ProgressLogger | None) -> tuple[int, str, float, str]:
    started = time.perf_counter()
    worker = _worker_number()
    if logger:
        logger.event("hash", "start_file", worker=worker, source_path=path)
    full_hash = sha256_file(path)
    duration = time.perf_counter() - started
    if logger:
        logger.event("hash", "hashed", worker=worker, source_path=path, hash_prefix=full_hash[:12], duration_s=f"{duration:.3f}")
    return file_id, full_hash, duration, worker


def hash_files(conn: sqlite3.Connection, workers: int = 1, logger: ProgressLogger | None = None, run_id: int | None = None) -> dict[str, int]:
    with phase_timer(logger, "hash", workers=workers):
        init_db(conn)
        rows = conn.execute(
            """
            SELECT f.id, f.source_path, h.hash_status
            FROM files f
            LEFT JOIN hashes h ON h.file_id = f.id
            WHERE f.kind IN ('media', 'sidecar')
            ORDER BY f.source_path
            """
        ).fetchall()
        total = len(rows)
        pending = []
        skipped = 0
        for index, row in enumerate(rows, start=1):
            if row["hash_status"] == "hashed":
                skipped += 1
                if logger:
                    logger.event("hash", "skip_already_hashed", source_path=row["source_path"], remaining_files=total - index)
            else:
                pending.append(row)
        if logger:
            logger.event("hash", "queued", files_considered=total, pending_files=len(pending), skipped_files=skipped)
        done = 0
        committed_through = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="hash_worker") as pool:
            futures = {pool.submit(_hash_one, row["id"], row["source_path"], logger): row["id"] for row in pending}
            for future in concurrent.futures.as_completed(futures):
                file_id, full_hash, _duration, _worker = future.result()
                conn.execute(
                    """
                    INSERT INTO hashes (file_id, algorithm, full_hash, hash_prefix, hash_status, hash_run_id, hashed_at)
                    VALUES (?, 'sha256', ?, ?, 'hashed', ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(file_id) DO UPDATE SET
                      algorithm='sha256',
                      full_hash=excluded.full_hash,
                      hash_prefix=excluded.hash_prefix,
                      hash_status='hashed',
                      hash_run_id=excluded.hash_run_id,
                      hashed_at=CURRENT_TIMESTAMP
                    """,
                    (file_id, full_hash, full_hash[:12], run_id),
                )
                done += 1
                committed_through = _commit_every(conn, done, committed_through)
        conn.commit()
        return {"hashed": done, "skipped_already_hashed": skipped}


def _run_exiftool(file_id: int, path: str, logger: ProgressLogger | None) -> tuple[int, str, str, dict | None, str | None, float, str]:
    started = time.perf_counter()
    worker = _worker_number()
    if logger:
        logger.event("metadata", "start_file", worker=worker, source_path=path)
    proc = subprocess.run(
        ["exiftool", "-json", "-n", path],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        return file_id, path, "error", None, proc.stderr.strip() or f"exiftool exited {proc.returncode}", time.perf_counter() - started, worker
    try:
        payload = json.loads(proc.stdout)
        return file_id, path, "ok", payload[0] if payload else {}, None, time.perf_counter() - started, worker
    except json.JSONDecodeError as exc:
        return file_id, path, "error", None, str(exc), time.perf_counter() - started, worker


def extract_metadata(conn: sqlite3.Connection, workers: int = 2, logger: ProgressLogger | None = None, run_id: int | None = None) -> dict[str, int]:
    with phase_timer(logger, "metadata", workers=workers):
        init_db(conn)
        rows = conn.execute(
            """
            SELECT f.id, f.source_path, m.metadata_status
            FROM files f
            LEFT JOIN metadata m ON m.file_id = f.id
            WHERE f.kind = 'media'
            ORDER BY f.source_path
            """
        ).fetchall()
        total = len(rows)
        pending = []
        skipped = 0
        for index, row in enumerate(rows, start=1):
            if row["metadata_status"] in {"ok", "error"}:
                skipped += 1
                if logger:
                    logger.event("metadata", "skip_metadata_cached", source_path=row["source_path"], metadata_status=row["metadata_status"], remaining_files=total - index)
            else:
                pending.append(row)
        if logger:
            logger.event("metadata", "queued", files_considered=total, pending_files=len(pending), skipped_files=skipped)
        done = 0
        errors = 0
        committed_through = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="metadata_worker") as pool:
            futures = {pool.submit(_run_exiftool, row["id"], row["source_path"], logger): row["id"] for row in pending}
            for future in concurrent.futures.as_completed(futures):
                file_id, path, status, data, error, duration, worker = future.result()
                data = data or {}
                if logger:
                    action = "extracted" if status == "ok" else "error"
                    logger.event("metadata", action, worker=worker, source_path=path, metadata_status=status, error=error, duration_s=f"{duration:.3f}")
                conn.execute(
                """
                INSERT INTO metadata (
                  file_id, exiftool_json, datetime_original, create_date, media_create_date,
                  quicktime_create_date, offset_time_original, mime_type, file_type,
                  metadata_status, metadata_error, metadata_run_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_id) DO UPDATE SET
                  exiftool_json=excluded.exiftool_json,
                  datetime_original=excluded.datetime_original,
                  create_date=excluded.create_date,
                  media_create_date=excluded.media_create_date,
                  quicktime_create_date=excluded.quicktime_create_date,
                  offset_time_original=excluded.offset_time_original,
                  mime_type=excluded.mime_type,
                  file_type=excluded.file_type,
                  metadata_status=excluded.metadata_status,
                  metadata_error=excluded.metadata_error,
                  metadata_run_id=excluded.metadata_run_id
                """,
                (
                    file_id,
                    json.dumps(data, sort_keys=True) if data else None,
                    data.get("DateTimeOriginal"),
                    data.get("CreateDate"),
                    data.get("MediaCreateDate") or data.get("TrackCreateDate"),
                    data.get("QuickTime:CreateDate") or data.get("CreateDate"),
                    data.get("OffsetTimeOriginal"),
                    data.get("MIMEType"),
                    data.get("FileType"),
                    status,
                    error,
                    run_id,
                ),
                )
                done += 1
                errors += int(status == "error")
                committed_through = _commit_every(conn, done, committed_through)
        conn.commit()
        return {"metadata": done, "skipped_metadata_cached": skipped, "metadata_errors": errors}


DATE_PATTERNS = [
    re.compile(r"(?P<y>20\d{2}|19\d{2})[-_:.]?(?P<m>\d{2})[-_:.]?(?P<d>\d{2})[ T_-]?(?P<h>\d{2})?[-_:.]?(?P<mi>\d{2})?[-_:.]?(?P<s>\d{2})?"),
]


def parse_datetime(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    text = str(value).strip()
    candidates = [
        text,
        text.replace(":", "-", 2),
        text.replace(" ", "T"),
    ]
    for candidate in candidates:
        try:
            parsed = dt.datetime.fromisoformat(candidate)
            return parsed.replace(tzinfo=None)
        except ValueError:
            pass
    for pattern in DATE_PATTERNS:
        match = pattern.search(text)
        if match:
            parts = match.groupdict()
            try:
                return dt.datetime(
                    int(parts["y"]),
                    int(parts["m"]),
                    int(parts["d"]),
                    int(parts.get("h") or 0),
                    int(parts.get("mi") or 0),
                    int(parts.get("s") or 0),
                )
            except ValueError:
                return None
    return None


def safe_stem(stem: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip(".-_")
    return cleaned[:80] or "unnamed"


def _select_date(row: sqlite3.Row) -> tuple[dt.datetime | None, str, str, list[str]]:
    fields = [
        ("DateTimeOriginal", "high", row["datetime_original"]),
        ("CreateDate", "high", row["create_date"]),
        ("MediaCreateDate", "high", row["media_create_date"]),
        ("QuickTime:CreateDate", "high", row["quicktime_create_date"]),
        ("filename", "medium", row["basename"]),
        ("filesystem", "low", row["fs_created_at"] or row["fs_modified_at"]),
    ]
    candidates: list[tuple[str, str, dt.datetime]] = []
    for source, confidence, value in fields:
        parsed = parse_datetime(value)
        if parsed:
            candidates.append((source, confidence, parsed))
    warnings: list[str] = []
    high_dates = {item[2].date() for item in candidates if item[1] == "high"}
    if len(high_dates) > 1:
        warnings.append("conflicting_dates")
    if not candidates:
        warnings.append("no_metadata_date")
        return None, "unknown", "unknown", warnings
    selected = candidates[0]
    now_year = dt.datetime.now().year
    if selected[2].year < 1970 or selected[2].year > now_year + 1:
        warnings.append("suspicious_date")
    return selected[2], selected[0], selected[1], warnings


def _make_group(conn: sqlite3.Connection, group_type: str, key: str, confidence: str) -> int:
    conn.execute(
        "INSERT OR IGNORE INTO groups (group_type, group_key, confidence) VALUES (?, ?, ?)",
        (group_type, key, confidence),
    )
    return conn.execute(
        "SELECT id FROM groups WHERE group_type = ? AND group_key = ?", (group_type, key)
    ).fetchone()["id"]


def _record_member(conn: sqlite3.Connection, group_id: int, file_id: int, role: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO group_members (group_id, file_id, role) VALUES (?, ?, ?)",
        (group_id, file_id, role),
    )


def plan(conn: sqlite3.Connection, dest: str | Path, logger: ProgressLogger | None = None, run_id: int | None = None) -> dict[str, int]:
    with phase_timer(logger, "plan", dest=dest, run_id=run_id):
        init_db(conn)
        dest_root = Path(dest).expanduser().resolve()
        row_filter = "AND f.last_seen_run_id = ?" if run_id is not None else ""
        row_args = (run_id,) if run_id is not None else ()
        rows = conn.execute(
        f"""
        SELECT f.*, h.full_hash, h.hash_prefix, m.datetime_original, m.create_date,
               m.media_create_date, m.quicktime_create_date, m.offset_time_original
        FROM files f
        LEFT JOIN hashes h ON h.file_id = f.id
        LEFT JOIN metadata m ON m.file_id = f.id
        WHERE f.kind IN ('media', 'sidecar')
        {row_filter}
        ORDER BY f.source_path
        """,
        row_args,
        ).fetchall()
        current_file_ids = [row["id"] for row in rows]
        if run_id is None:
            conn.execute("DELETE FROM group_members")
            conn.execute("DELETE FROM groups")
            conn.execute("DELETE FROM plan")
        elif current_file_ids:
            placeholders = ",".join("?" for _ in current_file_ids)
            conn.execute(f"DELETE FROM plan WHERE file_id IN ({placeholders})", current_file_ids)
        duplicate_rows = conn.execute(
            """
            SELECT f.id, f.source_relpath, h.full_hash
            FROM files f
            JOIN hashes h ON h.file_id = f.id
            WHERE f.kind = 'media'
            ORDER BY f.source_path
            """
        ).fetchall()
        by_hash: dict[str, list[sqlite3.Row]] = {}
        primaries = [row for row in rows if row["kind"] == "media"]
        sidecars = [row for row in rows if row["kind"] == "sidecar"]
        total_to_plan = len(primaries) + len(sidecars)
        processed_plan = 0
        if logger:
            logger.event("plan", "loaded_files", files_considered=total_to_plan, media_files=len(primaries), sidecar_files=len(sidecars))
        for row in duplicate_rows:
            if row["full_hash"]:
                by_hash.setdefault(row["full_hash"], []).append(row)
        duplicate_of: dict[int, int] = {}
        for full_hash, members in by_hash.items():
            if len(members) > 1:
                group_id = _make_group(conn, "exact_duplicate", full_hash, "high")
                canonical = sorted(members, key=lambda r: (r["source_relpath"], r["id"]))[0]
                if logger:
                    logger.event("plan", "duplicate_group", hash_prefix=full_hash[:12], canonical_source=canonical["source_relpath"], members=len(members))
                for member in members:
                    duplicate_of[member["id"]] = canonical["id"]
                    _record_member(conn, group_id, member["id"], "canonical" if member["id"] == canonical["id"] else "duplicate")
        primary_by_key: dict[tuple[str, str], sqlite3.Row] = {}
        primary_plan: dict[int, tuple[Path, dt.datetime | None, str, str, list[str]]] = {}
        used_paths: set[str] = {
            row["destination_path"]
            for row in conn.execute("SELECT destination_path FROM plan WHERE destination_path IS NOT NULL")
        }
        planned = skipped = review = errors = 0
        committed_through = 0
        for row in primaries:
            started = time.perf_counter()
            if not row["hash_prefix"]:
                conn.execute(
                "INSERT INTO plan (file_id, action, warnings, plan_status, plan_run_id) VALUES (?, 'error', 'missing_hash', 'error', ?)",
                (row["id"], run_id),
                )
                errors += 1
                processed_plan += 1
                if logger:
                    logger.event("plan", "missing_hash", source_path=row["source_path"], remaining_files=total_to_plan - processed_plan, duration_s=f"{time.perf_counter() - started:.3f}")
                committed_through = _commit_every(conn, processed_plan, committed_through)
                continue
            if duplicate_of.get(row["id"]) and duplicate_of[row["id"]] != row["id"]:
                conn.execute(
                """
                INSERT INTO plan (file_id, action, duplicate_of_file_id, warnings, plan_status, plan_run_id)
                VALUES (?, 'skip_duplicate', ?, 'exact_duplicate', 'planned', ?)
                """,
                (row["id"], duplicate_of[row["id"]], run_id),
                )
                skipped += 1
                processed_plan += 1
                if logger:
                    logger.event("plan", "skip_duplicate", source_path=row["source_path"], remaining_files=total_to_plan - processed_plan, duration_s=f"{time.perf_counter() - started:.3f}")
                committed_through = _commit_every(conn, processed_plan, committed_through)
                continue
            capture, source, confidence, warnings = _select_date(row)
            if capture is None:
                rel_dir = Path("_needs_review") / "no_metadata_date"
                filename = f"{safe_stem(row['stem'])}__{row['hash_prefix']}{row['extension']}"
                review += 1
            elif "conflicting_dates" in warnings:
                rel_dir = Path("_needs_review") / "conflicting_dates"
                filename = f"{capture:%Y%m%d_%H%M%S}__{safe_stem(row['stem'])}__{row['hash_prefix']}{row['extension']}"
                review += 1
            elif "suspicious_date" in warnings:
                rel_dir = Path("_needs_review") / "suspicious_date"
                filename = f"{capture:%Y%m%d_%H%M%S}__{safe_stem(row['stem'])}__{row['hash_prefix']}{row['extension']}"
                review += 1
            else:
                rel_dir = Path(f"{capture:%Y}") / f"{capture:%Y-%m}" / f"{capture:%Y-%m-%d}"
                filename = f"{capture:%Y%m%d_%H%M%S}__{safe_stem(row['stem'])}__{row['hash_prefix']}{row['extension']}"
            candidate = dest_root / rel_dir / filename
            final_path = unique_path(candidate, used_paths)
            used_paths.add(str(final_path))
            primary_plan[row["id"]] = (final_path, capture, source, confidence, warnings)
            primary_by_key[(str(Path(row["source_path"]).parent), row["stem"].lower())] = row
            conn.execute(
                """
                INSERT INTO plan (
                  file_id, action, destination_path, capture_datetime, date_source,
                  date_confidence, warnings, plan_status, plan_run_id
                )
                VALUES (?, 'copy', ?, ?, ?, ?, ?, 'planned', ?)
                """,
                (
                    row["id"],
                    str(final_path),
                    capture.isoformat() if capture else None,
                    source,
                    confidence,
                    ",".join(warnings),
                    run_id,
                ),
            )
            planned += 1
            processed_plan += 1
            if logger:
                logger.event(
                    "plan",
                    "plan_copy",
                    source_path=row["source_path"],
                    destination_path=str(final_path),
                    date_source=source,
                    date_confidence=confidence,
                    review_reason=",".join(warnings) or None,
                    remaining_files=total_to_plan - processed_plan,
                    duration_s=f"{time.perf_counter() - started:.3f}",
                )
            committed_through = _commit_every(conn, processed_plan, committed_through)
        for row in sidecars:
            started = time.perf_counter()
            key = (str(Path(row["source_path"]).parent), row["stem"].lower())
            primary = primary_by_key.get(key)
            if not primary or primary["id"] not in primary_plan:
                rel = Path("_needs_review") / "unmatched_sidecars"
                filename = f"{safe_stem(row['stem'])}__{row['hash_prefix'] or 'unhashed'}{row['extension']}"
                final_path = unique_path(dest_root / rel / filename, used_paths)
                warnings = ["unmatched_sidecar"]
                review += 1
                action = "plan_unmatched_sidecar"
            else:
                group_id = _make_group(conn, "sidecar", f"{key[0]}::{key[1]}", "high")
                _record_member(conn, group_id, primary["id"], "primary")
                _record_member(conn, group_id, row["id"], "sidecar")
                primary_dest, capture, source, confidence, _ = primary_plan[primary["id"]]
                prefix = primary["hash_prefix"]
                base_time = capture.strftime("%Y%m%d_%H%M%S") if capture else "unknown_date"
                final_path = unique_path(primary_dest.parent / f"{base_time}__{safe_stem(row['stem'])}__{prefix}{row['extension']}", used_paths)
                warnings = []
                action = "plan_sidecar"
            used_paths.add(str(final_path))
            conn.execute(
                """
                INSERT INTO plan (file_id, action, destination_path, warnings, plan_status, plan_run_id)
                VALUES (?, 'copy', ?, ?, 'planned', ?)
                """,
                (row["id"], str(final_path), ",".join(warnings), run_id),
            )
            planned += 1
            processed_plan += 1
            if logger:
                logger.event("plan", action, source_path=row["source_path"], destination_path=str(final_path), review_reason=",".join(warnings) or None, remaining_files=total_to_plan - processed_plan, duration_s=f"{time.perf_counter() - started:.3f}")
            committed_through = _commit_every(conn, processed_plan, committed_through)
        conn.commit()
        return {"planned": planned, "skipped_duplicates": skipped, "needs_review": review, "plan_errors": errors}


def unique_path(path: Path, used_paths: set[str]) -> Path:
    candidate = path
    counter = 2
    while str(candidate) in used_paths:
        candidate = path.with_name(f"{path.stem}__copy{counter}{path.suffix}")
        counter += 1
    return candidate


def _copy_one(row: sqlite3.Row, total: int, index: int, logger: ProgressLogger | None) -> dict[str, object]:
    started = time.perf_counter()
    dest = Path(row["destination_path"])
    worker = _worker_number()
    remaining = total - index
    try:
        if logger:
            logger.event("copy", "start_file", worker=worker, source_path=row["source_path"], destination_path=str(dest), remaining_files=remaining)
        if dest.exists():
            if dest.stat().st_size == row["size"] and sha256_file(dest) == row["full_hash"]:
                if logger:
                    logger.event("copy", "skip_existing_matches_hash", worker=worker, source_path=row["source_path"], destination_path=str(dest), remaining_files=remaining, duration_s=f"{time.perf_counter() - started:.3f}")
                return {
                    "file_id": row["id"],
                    "destination_path": str(dest),
                    "bytes_copied": row["size"],
                    "status": "already_exists",
                    "error": None,
                }
            raise FileExistsError(f"destination exists with different content: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            shutil.copyfile(row["source_path"], tmp_path)
            if tmp_path.stat().st_size != row["size"]:
                raise OSError("copied size mismatch")
            os.replace(tmp_path, dest)
            shutil.copystat(row["source_path"], dest, follow_symlinks=True)
        finally:
            if tmp_path.exists():
                tmp_path.unlink()
        if logger:
            logger.event("copy", "copied", worker=worker, source_path=row["source_path"], destination_path=str(dest), bytes_copied=row["size"], remaining_files=remaining, duration_s=f"{time.perf_counter() - started:.3f}")
        return {
            "file_id": row["id"],
            "destination_path": str(dest),
            "bytes_copied": row["size"],
            "status": "copied",
            "error": None,
        }
    except Exception as exc:
        if logger:
            logger.event("copy", "error", worker=worker, source_path=row["source_path"], destination_path=str(dest), error=exc, remaining_files=remaining, duration_s=f"{time.perf_counter() - started:.3f}")
        return {
            "file_id": row["id"],
            "destination_path": str(dest),
            "bytes_copied": 0,
            "status": "error",
            "error": str(exc),
        }


def copy_files(conn: sqlite3.Connection, workers: int = 1, logger: ProgressLogger | None = None, run_id: int | None = None) -> dict[str, int]:
    with phase_timer(logger, "copy", workers=workers):
        init_db(conn)
        rows = conn.execute(
        """
        SELECT f.id, f.source_path, f.size, h.full_hash, p.destination_path,
               c.copy_status, v.verified, v.destination_hash AS verified_hash,
               v.destination_path AS verified_destination_path
        FROM plan p
        JOIN files f ON f.id = p.file_id
        LEFT JOIN hashes h ON h.file_id = f.id
        LEFT JOIN copy_results c ON c.file_id = f.id
        LEFT JOIN verify_results v ON v.file_id = f.id
        WHERE p.action = 'copy' AND p.plan_status = 'planned'
        ORDER BY p.destination_path
        """
        ).fetchall()
        total = len(rows)
        if logger:
            logger.event("copy", "queued", files_considered=total)
        copied = already = skipped_verified = errors = 0
        pending: list[tuple[int, sqlite3.Row]] = []
        processed = 0
        committed_through = 0
        for index, row in enumerate(rows, start=1):
            already_verified = (
                row["copy_status"] in {"copied", "already_exists"}
                and row["verified"] == 1
                and row["verified_hash"] == row["full_hash"]
                and row["verified_destination_path"] == row["destination_path"]
            )
            if already_verified:
                skipped_verified += 1
                if logger:
                    logger.event(
                        "copy",
                        "skip_already_copied",
                        worker="main",
                        source_path=row["source_path"],
                        destination_path=row["destination_path"],
                        remaining_files=total - index,
                    )
                processed += 1
                committed_through = _commit_every(conn, processed, committed_through)
                continue
            pending.append((index, row))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="copy_worker") as pool:
            futures = [
                pool.submit(_copy_one, row, total, index, logger)
                for index, row in pending
            ]
            for future in concurrent.futures.as_completed(futures):
                result = future.result()
                conn.execute(
                    """
                    INSERT INTO copy_results (file_id, destination_path, bytes_copied, copy_status, copy_error, copy_run_id, copied_at)
                    VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(file_id) DO UPDATE SET destination_path=excluded.destination_path,
                      bytes_copied=excluded.bytes_copied, copy_status=excluded.copy_status,
                      copy_error=excluded.copy_error, copy_run_id=excluded.copy_run_id,
                      copied_at=CURRENT_TIMESTAMP
                    """,
                    (
                        result["file_id"],
                        result["destination_path"],
                        result["bytes_copied"],
                        result["status"],
                        result["error"],
                        run_id,
                    ),
                )
                copied += int(result["status"] == "copied")
                already += int(result["status"] == "already_exists")
                errors += int(result["status"] == "error")
                processed += 1
                committed_through = _commit_every(conn, processed, committed_through)
        conn.commit()
        return {
            "copied": copied,
            "already_exists": already,
            "skipped_already_copied": skipped_verified,
            "copy_errors": errors,
        }


def _verify_one(row: sqlite3.Row, total: int, index: int, logger: ProgressLogger | None) -> dict[str, object]:
    started = time.perf_counter()
    worker = _worker_number()
    dest = Path(row["destination_path"])
    remaining = total - index
    try:
        if logger:
            logger.event("verify", "start_file", worker=worker, destination_path=str(dest), remaining_files=remaining)
        size = dest.stat().st_size
        digest = sha256_file(dest)
        if size != row["size"] or digest != row["full_hash"]:
            raise OSError("destination size or hash mismatch")
        if logger:
            logger.event("verify", "verified", worker=worker, destination_path=str(dest), destination_size=size, hash_prefix=digest[:12], remaining_files=remaining, duration_s=f"{time.perf_counter() - started:.3f}")
        return {
            "file_id": row["id"],
            "destination_path": str(dest),
            "destination_size": size,
            "destination_hash": digest,
            "verified": 1,
            "error": None,
        }
    except Exception as exc:
        if logger:
            logger.event("verify", "error", worker=worker, destination_path=str(dest), error=exc, remaining_files=remaining, duration_s=f"{time.perf_counter() - started:.3f}")
        return {
            "file_id": row["id"],
            "destination_path": str(dest),
            "destination_size": None,
            "destination_hash": None,
            "verified": 0,
            "error": str(exc),
        }


def verify_files(conn: sqlite3.Connection, workers: int = 1, logger: ProgressLogger | None = None, run_id: int | None = None) -> dict[str, int]:
    with phase_timer(logger, "verify", workers=workers):
        init_db(conn)
        rows = conn.execute(
        """
        SELECT f.id, f.size, h.full_hash, COALESCE(c.destination_path, p.destination_path) AS destination_path
        FROM plan p
        JOIN files f ON f.id = p.file_id
        LEFT JOIN hashes h ON h.file_id = f.id
        LEFT JOIN copy_results c ON c.file_id = f.id
        WHERE p.action = 'copy' AND p.plan_status = 'planned'
        ORDER BY p.destination_path
        """
        ).fetchall()
        total = len(rows)
        if logger:
            logger.event("verify", "queued", files_considered=total)
        verified = skipped = errors = 0
        pending: list[tuple[int, sqlite3.Row]] = []
        processed = 0
        committed_through = 0
        for index, row in enumerate(rows, start=1):
            existing = conn.execute(
                """
                SELECT verified FROM verify_results
                WHERE file_id = ?
                  AND verified = 1
                  AND destination_path = ?
                  AND destination_hash = ?
                """,
                (row["id"], row["destination_path"], row["full_hash"]),
            ).fetchone()
            if existing:
                skipped += 1
                if logger:
                    logger.event("verify", "skip_already_verified", worker="main", destination_path=row["destination_path"], remaining_files=total - index)
                processed += 1
                committed_through = _commit_every(conn, processed, committed_through)
                continue
            pending.append((index, row))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="verify_worker") as pool:
            futures = [
                pool.submit(_verify_one, row, total, index, logger)
                for index, row in pending
            ]
            for future in concurrent.futures.as_completed(futures):
                result = future.result()
                conn.execute(
                    """
                    INSERT INTO verify_results (
                      file_id, destination_path, destination_size, destination_hash,
                      verified, verify_error, verify_run_id, verified_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(file_id) DO UPDATE SET destination_path=excluded.destination_path,
                      destination_size=excluded.destination_size,
                      destination_hash=excluded.destination_hash,
                      verified=excluded.verified,
                      verify_error=excluded.verify_error,
                      verify_run_id=excluded.verify_run_id,
                      verified_at=CURRENT_TIMESTAMP
                    """,
                    (
                        result["file_id"],
                        result["destination_path"],
                        result["destination_size"],
                        result["destination_hash"],
                        result["verified"],
                        result["error"],
                        run_id,
                    ),
                )
                verified += int(result["verified"] == 1)
                errors += int(result["verified"] == 0)
                processed += 1
                committed_through = _commit_every(conn, processed, committed_through)
        conn.commit()
        return {"verified": verified, "skipped_already_verified": skipped, "verify_errors": errors}


def write_jsonl(path: Path, rows: Iterable[sqlite3.Row | dict]) -> int:
    count = 0
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            obj = dict(row)
            handle.write(json.dumps(obj, sort_keys=True) + "\n")
            count += 1
    return count


def report(conn: sqlite3.Connection, out_dir: str | Path, logger: ProgressLogger | None = None, run_id: int | None = None) -> dict[str, int | str | None]:
    with phase_timer(logger, "report", out_dir=out_dir, run_id=run_id):
        init_db(conn)
        timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        run_suffix = f"run-{run_id}" if run_id is not None else "manual"
        out = Path(out_dir) / f"{timestamp}_{run_suffix}"
        out.mkdir(parents=True, exist_ok=True)
        counts: dict[str, int | str | None] = {
            "report_dir": str(out),
            "run_id": run_id,
        }
        delta_filter = "WHERE plan_run_id = ?" if run_id is not None else ""
        delta_args = (run_id,) if run_id is not None else ()

        counts["copy_plan_delta"] = write_jsonl(
            out / "copy_plan_delta.jsonl",
            conn.execute(f"SELECT * FROM plan {delta_filter} ORDER BY file_id", delta_args),
        )
        counts["copy_plan_total"] = write_jsonl(out / "copy_plan_total.jsonl", conn.execute("SELECT * FROM plan ORDER BY file_id"))
        if logger:
            logger.event("report", "wrote", path=str(out / "copy_plan_delta.jsonl"), rows=counts["copy_plan_delta"])
            logger.event("report", "wrote", path=str(out / "copy_plan_total.jsonl"), rows=counts["copy_plan_total"])
        duplicate_sql = """
        SELECT g.group_key, gm.file_id, gm.role, f.source_path
        FROM groups g JOIN group_members gm ON gm.group_id = g.id
        JOIN files f ON f.id = gm.file_id
        WHERE g.group_type = 'exact_duplicate'
        {extra}
        ORDER BY g.group_key, gm.role, f.source_path
        """
        counts["duplicates_delta"] = write_jsonl(
            out / "duplicates_delta.jsonl",
            conn.execute(duplicate_sql.format(extra="AND f.last_seen_run_id = ?" if run_id is not None else ""), delta_args),
        )
        counts["duplicates_total"] = write_jsonl(
            out / "duplicates_total.jsonl",
            conn.execute(duplicate_sql.format(extra="")),
        )
        counts["needs_review_delta"] = write_jsonl(out / "needs_review_delta.jsonl", conn.execute(f"SELECT * FROM plan WHERE (destination_path LIKE '%/_needs_review/%' OR warnings <> '') {'AND plan_run_id = ?' if run_id is not None else ''} ORDER BY file_id", delta_args))
        counts["needs_review_total"] = write_jsonl(out / "needs_review_total.jsonl", conn.execute("SELECT * FROM plan WHERE destination_path LIKE '%/_needs_review/%' OR warnings <> '' ORDER BY file_id"))
        counts["unmatched_sidecars_delta"] = write_jsonl(out / "unmatched_sidecars_delta.jsonl", conn.execute(f"SELECT * FROM plan WHERE warnings LIKE '%unmatched_sidecar%' {'AND plan_run_id = ?' if run_id is not None else ''} ORDER BY file_id", delta_args))
        counts["unmatched_sidecars_total"] = write_jsonl(out / "unmatched_sidecars_total.jsonl", conn.execute("SELECT * FROM plan WHERE warnings LIKE '%unmatched_sidecar%' ORDER BY file_id"))
        counts["copy_errors_delta"] = write_jsonl(out / "copy_errors_delta.jsonl", conn.execute(f"SELECT * FROM copy_results WHERE copy_status = 'error' {'AND copy_run_id = ?' if run_id is not None else ''} ORDER BY file_id", delta_args))
        counts["copy_errors_total"] = write_jsonl(out / "copy_errors_total.jsonl", conn.execute("SELECT * FROM copy_results WHERE copy_status = 'error' ORDER BY file_id"))
        counts["verify_errors_delta"] = write_jsonl(out / "verify_errors_delta.jsonl", conn.execute(f"SELECT * FROM verify_results WHERE verified = 0 {'AND verify_run_id = ?' if run_id is not None else ''} ORDER BY file_id", delta_args))
        counts["verify_errors_total"] = write_jsonl(out / "verify_errors_total.jsonl", conn.execute("SELECT * FROM verify_results WHERE verified = 0 ORDER BY file_id"))
        for name in ("duplicates_delta", "duplicates_total", "needs_review_delta", "needs_review_total", "unmatched_sidecars_delta", "unmatched_sidecars_total", "copy_errors_delta", "copy_errors_total", "verify_errors_delta", "verify_errors_total"):
            if logger:
                logger.event("report", "wrote", path=str(out / f"{name}.jsonl"), rows=counts[name])

        def scalar(sql: str, args: tuple = ()) -> int:
            return int(conn.execute(sql, args).fetchone()["n"])

        delta = {
            "files_seen": scalar("SELECT COUNT(*) AS n FROM files WHERE last_seen_run_id = ?", delta_args) if run_id is not None else 0,
            "files_changed_or_new": scalar("SELECT COUNT(*) AS n FROM files WHERE changed_run_id = ?", delta_args) if run_id is not None else 0,
            "media_files_seen": scalar("SELECT COUNT(*) AS n FROM files WHERE kind = 'media' AND last_seen_run_id = ?", delta_args) if run_id is not None else 0,
            "sidecar_files_seen": scalar("SELECT COUNT(*) AS n FROM files WHERE kind = 'sidecar' AND last_seen_run_id = ?", delta_args) if run_id is not None else 0,
            "bytes_planned": scalar("SELECT COALESCE(SUM(f.size), 0) AS n FROM plan p JOIN files f ON f.id = p.file_id WHERE p.action = 'copy' AND p.plan_run_id = ?", delta_args) if run_id is not None else 0,
            "files_copied": scalar("SELECT COUNT(*) AS n FROM copy_results WHERE copy_status IN ('copied', 'already_exists') AND copy_run_id = ?", delta_args) if run_id is not None else 0,
            "files_verified": scalar("SELECT COUNT(*) AS n FROM verify_results WHERE verified = 1 AND verify_run_id = ?", delta_args) if run_id is not None else 0,
            "exact_duplicates": scalar("SELECT COUNT(*) AS n FROM plan WHERE action = 'skip_duplicate' AND plan_run_id = ?", delta_args) if run_id is not None else 0,
            "unknown_dates": scalar("SELECT COUNT(*) AS n FROM plan WHERE warnings LIKE '%no_metadata_date%' AND plan_run_id = ?", delta_args) if run_id is not None else 0,
            "conflicting_or_suspicious_dates": scalar("SELECT COUNT(*) AS n FROM plan WHERE (warnings LIKE '%conflicting_dates%' OR warnings LIKE '%suspicious_date%') AND plan_run_id = ?", delta_args) if run_id is not None else 0,
            "unmatched_sidecars": scalar("SELECT COUNT(*) AS n FROM plan WHERE warnings LIKE '%unmatched_sidecar%' AND plan_run_id = ?", delta_args) if run_id is not None else 0,
            "errors": scalar(
                """
                SELECT
                  (SELECT COUNT(*) FROM plan WHERE plan_status = 'error' AND plan_run_id = ?) +
                  (SELECT COUNT(*) FROM copy_results WHERE copy_status = 'error' AND copy_run_id = ?) +
                  (SELECT COUNT(*) FROM verify_results WHERE verified = 0 AND verify_run_id = ?) AS n
                """,
                (run_id, run_id, run_id),
            ) if run_id is not None else 0,
        }
        total_summary = {
            "files_scanned": scalar("SELECT COUNT(*) AS n FROM files"),
            "media_files": scalar("SELECT COUNT(*) AS n FROM files WHERE kind = 'media'"),
            "sidecar_files": scalar("SELECT COUNT(*) AS n FROM files WHERE kind = 'sidecar'"),
            "bytes_planned": scalar("SELECT COALESCE(SUM(f.size), 0) AS n FROM plan p JOIN files f ON f.id = p.file_id WHERE p.action = 'copy'"),
            "files_copied": scalar("SELECT COUNT(*) AS n FROM copy_results WHERE copy_status IN ('copied', 'already_exists')"),
            "files_verified": scalar("SELECT COUNT(*) AS n FROM verify_results WHERE verified = 1"),
            "exact_duplicates": scalar("SELECT COUNT(*) AS n FROM plan WHERE action = 'skip_duplicate'"),
            "unknown_dates": scalar("SELECT COUNT(*) AS n FROM plan WHERE warnings LIKE '%no_metadata_date%'"),
            "conflicting_or_suspicious_dates": scalar("SELECT COUNT(*) AS n FROM plan WHERE warnings LIKE '%conflicting_dates%' OR warnings LIKE '%suspicious_date%'"),
            "unmatched_sidecars": scalar("SELECT COUNT(*) AS n FROM plan WHERE warnings LIKE '%unmatched_sidecar%'"),
            "errors": scalar(
                """
                SELECT
                  (SELECT COUNT(*) FROM plan WHERE plan_status = 'error') +
                  (SELECT COUNT(*) FROM copy_results WHERE copy_status = 'error') +
                  (SELECT COUNT(*) FROM verify_results WHERE verified = 0) AS n
                """
            ),
        }
        with (out / "summary.txt").open("w", encoding="utf-8") as handle:
            handle.write(f"run_id: {run_id}\n")
            handle.write("\n[delta]\n")
            for key, value in delta.items():
                handle.write(f"{key}: {value}\n")
            handle.write("\n[totals]\n")
            for key, value in total_summary.items():
                handle.write(f"{key}: {value}\n")
        if logger:
            logger.event("report", "wrote", path=str(out / "summary.txt"), rows=len(delta) + len(total_summary))
        return counts | {f"delta_{k}": v for k, v in delta.items()} | {f"total_{k}": v for k, v in total_summary.items()}
