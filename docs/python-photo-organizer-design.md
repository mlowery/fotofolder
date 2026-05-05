# Python Photo Organizer Design

This document is the implementation starting point for a Python tool that reorganizes a large photo/video archive into a deterministic date-based folder layout.

## Goal

Build a Python CLI tool that scans a source photo/video archive, plans a safe destination layout, copies files and sidecars into that layout, and verifies the result. The tool must never modify originals. It should be restartable, auditable, and configurable enough to handle a large HDD-backed archive without starting over after failures.

## Non-Goals

- Do not edit, rewrite, transcode, recompress, or normalize media files.
- Do not delete source files.
- Do not move source files.
- Do not infer albums, people, events, or semantic metadata.
- Do not build a GUI.
- Do not implement image metadata parsing from scratch when ExifTool can provide it.
- Do not make folder layout user-configurable in the first version.

## Core Decisions

- Language: Python.
- State store: SQLite.
- Metadata engine: ExifTool called from Python.
- Primary operation: copy, never move.
- Destination layout: hard-coded date hierarchy.
- Conflict resolution: content hashing.
- Originals: read-only from the tool's perspective.
- Sidecars: copied with their primary media file when confidently matched.
- Parallelism: configurable by phase, with conservative defaults for HDDs.

## Destination Layout

The destination layout is fixed:

```text
DEST_ROOT/
  YYYY/
    YYYY-MM/
      YYYY-MM-DD/
        YYYYMMDD_HHMMSS__original-stem__hash12.ext
```

Example:

```text
DEST_ROOT/
  2026/
    2026-04/
      2026-04-29/
        20260429_153012__IMG_1234__9f31a0c2d4e5.heic
        20260429_153012__IMG_1234__81b07e5aa012.mov
```

Unknown or unsafe dates go to review folders:

```text
DEST_ROOT/
  _needs_review/
    no_metadata_date/
    conflicting_dates/
    suspicious_date/
    unmatched_sidecars/
```

Filename rules:

- Preserve original extension, preferably lowercased.
- Preserve sanitized original stem.
- Include a 12-character hash prefix.
- Never overwrite an existing destination.
- If a destination path still collides, append `__copyN` before the extension.

## CLI Shape

Proposed commands:

```bash
.venv/bin/python -m photo_organizer scan --source /Volumes/Photos --db manifest.sqlite
.venv/bin/python -m photo_organizer metadata --db manifest.sqlite
.venv/bin/python -m photo_organizer hash --db manifest.sqlite --hash-workers 2
.venv/bin/python -m photo_organizer plan --db manifest.sqlite --dest /Volumes/NewPhotos
.venv/bin/python -m photo_organizer copy --db manifest.sqlite --copy-workers 2
.venv/bin/python -m photo_organizer verify --db manifest.sqlite --verify-workers 2
.venv/bin/python -m photo_organizer report --db manifest.sqlite
```

Convenience command:

```bash
.venv/bin/python -m photo_organizer run \
  --source /Volumes/Photos \
  --dest /Volumes/NewPhotos \
  --db manifest.sqlite \
  --metadata-workers 2 \
  --hash-workers 2 \
  --copy-workers 2 \
  --verify-workers 2
```

Use `.venv/bin/python` per repo convention.

## Pipeline Phases

### 1. Scan

Walk the source tree and insert one row per discovered file.

Record:

- absolute source path
- relative source path
- basename
- extension
- size
- filesystem created time if available
- filesystem modified time
- scan status

Ignore known junk by default:

- `.DS_Store`
- `Thumbs.db`
- `__MACOSX`
- AppleDouble `._*`
- obvious cache/temp folders

Do not ignore unknown sidecars or metadata files.

### 2. Metadata

Run ExifTool in read-only mode against discovered media files.

Extract at minimum:

- `DateTimeOriginal`
- `CreateDate`
- `ModifyDate`
- `MediaCreateDate`
- `TrackCreateDate`
- `QuickTime:CreateDate`
- `OffsetTimeOriginal`
- `SubSecTimeOriginal`
- MIME type
- file type
- image width/height
- duration for video if available
- Apple content identifier if available

Store:

- raw ExifTool JSON
- parsed candidate dates
- metadata extraction status
- metadata warnings/errors

### 3. Hash

Compute a full-file content hash for every file that may be copied.

Default hash: SHA-256 for interoperability.

Optional later: BLAKE3 if speed becomes important.

Record:

- hash algorithm
- full hash
- hash prefix
- hash status

Hashing is required before planning final destination names.

### 4. Relationship Detection

Detect logical groups before planning destination paths.

Groups:

- exact duplicates
- RAW+JPEG pairs
- Live Photo still/video pairs
- primary media plus sidecars

Sidecar matching:

- Same directory and same stem.
- Known sidecar extensions:
  - `.xmp`
  - `.aae`
  - `.json`
  - `.dop`
  - `.pp3`
  - `.cos`
  - `.on1`
- If a sidecar cannot be confidently matched, place it in `_needs_review/unmatched_sidecars/`.

Live Photo matching:

- Prefer shared Apple content identifier if available.
- Otherwise match same source directory, same or close timestamp, and compatible still/video pair.

RAW+JPEG matching:

- Same source directory.
- Same stem.
- RAW extension plus JPEG/HEIC companion.

### 5. Date Resolution

Choose one canonical capture datetime per primary media file.

Priority:

1. `DateTimeOriginal`
2. `CreateDate`
3. video creation metadata such as QuickTime create date
4. sidecar date if confidently matched
5. filename date if clearly parseable
6. filesystem created/modified time as low-confidence fallback
7. unknown

Store:

- selected capture datetime
- date source
- confidence
- all candidate dates
- warning flags

Sidecars inherit the destination date folder of their matched primary file.

### 6. Plan

Generate destination paths without copying.

For primary media:

```text
YYYY/YYYY-MM/YYYY-MM-DD/YYYYMMDD_HHMMSS__stem__hash12.ext
```

For matched sidecars:

```text
same/date/folder/YYYYMMDD_HHMMSS__stem__primaryhash12.sidecarext
```

Exact duplicates:

- If same content hash and same media role, only one canonical destination copy is planned.
- All duplicate source paths are recorded.
- No source files are deleted.

Same name but different content:

- Both are copied because hash prefixes differ.

Plan output must be deterministic. Re-running `plan` with the same DB and same inputs should produce the same destination paths.

### 7. Copy

Copy planned files to destination.

Rules:

- Never overwrite.
- Copy to a temp file in the destination directory.
- Verify temp file size.
- Rename temp file to final destination.
- Preserve source mtime on destination if straightforward.
- Mark copy status in SQLite.

If final destination exists:

- If hash matches, mark as already copied and verified candidate.
- If hash differs, allocate a collision path or fail loudly depending on policy.

### 8. Verify

Verify destination files after copy.

Minimum:

- destination exists
- size matches
- destination SHA-256 matches source SHA-256

Record:

- destination size
- destination hash
- verified boolean
- verification timestamp
- verification error

## SQLite Schema

Initial schema can be simple and evolve during implementation.

```sql
CREATE TABLE files (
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
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE metadata (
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
  metadata_error TEXT
);

CREATE TABLE hashes (
  file_id INTEGER PRIMARY KEY REFERENCES files(id),
  algorithm TEXT NOT NULL,
  full_hash TEXT NOT NULL,
  hash_prefix TEXT NOT NULL,
  hash_status TEXT NOT NULL,
  hashed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE groups (
  id INTEGER PRIMARY KEY,
  group_type TEXT NOT NULL,
  group_key TEXT NOT NULL,
  confidence TEXT NOT NULL
);

CREATE TABLE group_members (
  group_id INTEGER NOT NULL REFERENCES groups(id),
  file_id INTEGER NOT NULL REFERENCES files(id),
  role TEXT NOT NULL,
  PRIMARY KEY (group_id, file_id)
);

CREATE TABLE plan (
  file_id INTEGER PRIMARY KEY REFERENCES files(id),
  action TEXT NOT NULL,
  destination_path TEXT,
  capture_datetime TEXT,
  date_source TEXT,
  date_confidence TEXT,
  duplicate_of_file_id INTEGER REFERENCES files(id),
  warnings TEXT,
  plan_status TEXT NOT NULL
);

CREATE TABLE copy_results (
  file_id INTEGER PRIMARY KEY REFERENCES files(id),
  destination_path TEXT,
  bytes_copied INTEGER,
  copy_status TEXT NOT NULL,
  copy_error TEXT,
  copied_at TEXT
);

CREATE TABLE verify_results (
  file_id INTEGER PRIMARY KEY REFERENCES files(id),
  destination_path TEXT,
  destination_size INTEGER,
  destination_hash TEXT,
  verified INTEGER NOT NULL DEFAULT 0,
  verify_error TEXT,
  verified_at TEXT
);
```

## Reports

The tool should emit reports as JSONL and human-readable summaries.

Reports:

- `copy_plan.jsonl`
- `duplicates.jsonl`
- `needs_review.jsonl`
- `unmatched_sidecars.jsonl`
- `copy_errors.jsonl`
- `verify_errors.jsonl`
- `summary.txt`

Summary should include:

- files scanned
- media files
- sidecar files
- bytes planned
- files copied
- files verified
- exact duplicates
- unknown dates
- conflicting/suspicious dates
- unmatched sidecars
- errors

## Parallelism

Parallelism is configurable per phase.

Defaults should be conservative for external HDDs:

- metadata workers: 2
- hash workers: 1 or 2
- copy workers: 1 or 2
- verify workers: 1 or 2

Reasoning:

- HDD random I/O can get slower with too many concurrent readers.
- Metadata extraction may benefit from modest parallelism.
- Hashing and copying are I/O-heavy.
- SSD destinations can tolerate more parallel verification than HDD destinations.

The implementation should make worker counts explicit CLI options.

## Safety Rules

- Source files are opened read-only.
- No source path is removed, renamed, chmodded, or rewritten.
- Destination writes use temp files plus atomic rename.
- No destination file is overwritten.
- Every copied file must be verified by hash.
- Existing destination files must be hash-checked before being trusted.
- The tool should be safe to interrupt and rerun.
- All important decisions are stored in SQLite and exported to JSONL.

## Implementation Milestones

1. Project scaffold with CLI and SQLite setup.
2. Scan phase.
3. Hash phase.
4. Basic date metadata extraction with ExifTool.
5. Hard-coded destination planner.
6. Copy phase with temp files and no-overwrite behavior.
7. Verify phase.
8. Duplicate detection by hash.
9. Sidecar matching and copying.
10. Reports.
11. Representative subset test.
12. Full archive dry run.

## Test Strategy

Create fixture directories with:

- same filename, same content
- same filename, different content
- different filename, same content
- files with EXIF dates
- files without EXIF dates
- filename-derived dates
- RAW+JPEG pair
- Live Photo-like HEIC/MOV pair
- matched sidecars
- unmatched sidecars
- existing destination file with same hash
- existing destination file with different hash

Tests should verify:

- source files are unchanged
- destination paths are deterministic
- no overwrites occur
- duplicates are recorded
- sidecars follow primaries
- unknown dates go to review
- interrupted copy can resume
- verified files have matching hashes

## Open Questions For Implementation

- Should the first version support only SHA-256, or include optional BLAKE3 immediately?
- Should exact duplicates be skipped by default or copied as separate files with hash-suffixed names?
- Should filesystem timestamps be used as low-confidence destination dates or should unknown metadata always go to `_needs_review/`?
- Should sidecar destination names use the primary media hash or the sidecar's own hash?
- Should the tool preserve original extension casing or normalize extensions to lowercase?

