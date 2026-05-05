from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from fotofolder.cli import main
from fotofolder.core import extract_metadata, scan

from helpers import write_file


def test_metadata_missing_exiftool_fails_phase(conn, tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    write_file(source / "IMG_20260429_153012.jpg", b"image")
    scan(conn, source)

    def missing_exiftool(*args, **kwargs):
        raise FileNotFoundError("exiftool")

    monkeypatch.setattr("fotofolder.core.subprocess.run", missing_exiftool)

    with pytest.raises(FileNotFoundError):
        extract_metadata(conn)

    assert conn.execute("SELECT COUNT(*) AS n FROM metadata").fetchone()["n"] == 0


def test_metadata_success_maps_exiftool_fields(conn, tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    write_file(source / "IMG_20260429_153012.jpg", b"image")
    scan(conn, source)

    def fake_exiftool(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps(
                [
                    {
                        "DateTimeOriginal": "2026:04:29 15:30:12",
                        "CreateDate": "2026:04:29 15:30:13",
                        "TrackCreateDate": "2026:04:29 15:30:14",
                        "OffsetTimeOriginal": "-06:00",
                        "MIMEType": "image/jpeg",
                        "FileType": "JPEG",
                    }
                ]
            ),
            stderr="",
        )

    monkeypatch.setattr("fotofolder.core.subprocess.run", fake_exiftool)

    result = extract_metadata(conn)

    assert result["metadata"] == 1
    assert result["metadata_errors"] == 0
    row = conn.execute(
        """
        SELECT datetime_original, create_date, media_create_date,
               offset_time_original, mime_type, file_type, metadata_status
        FROM metadata
        """
    ).fetchone()
    assert dict(row) == {
        "datetime_original": "2026:04:29 15:30:12",
        "create_date": "2026:04:29 15:30:13",
        "media_create_date": "2026:04:29 15:30:14",
        "offset_time_original": "-06:00",
        "mime_type": "image/jpeg",
        "file_type": "JPEG",
        "metadata_status": "ok",
    }


def test_quiet_cli_emits_json_stdout_and_no_progress_stderr(tmp_path: Path, capsys, monkeypatch) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    db = tmp_path / "manifest.sqlite"
    reports = tmp_path / "reports"
    write_file(source / "IMG_20260429_153012.jpg", b"image")

    def fake_exiftool(*args, **kwargs):
        return subprocess.CompletedProcess(args=args[0], returncode=0, stdout="[{}]", stderr="")

    monkeypatch.setattr("fotofolder.core.subprocess.run", fake_exiftool)

    status = main(
        [
            "--quiet",
            "run",
            "--source",
            str(source),
            "--dest",
            str(dest),
            "--db",
            str(db),
            "--reports",
            str(reports),
            "--dry-run",
        ]
    )

    captured = capsys.readouterr()
    assert status == 0
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["scan"]["scanned"] == 1
    assert payload["metadata"]["metadata"] == 1
    assert payload["hash"]["hashed"] == 1
    assert payload["plan"]["planned"] == 1


def test_standalone_phase_commands_compose(tmp_path: Path, capsys) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    db = tmp_path / "manifest.sqlite"
    write_file(source / "IMG_20260429_153012.jpg", b"image")

    commands = [
        ["--quiet", "scan", "--source", str(source), "--db", str(db)],
        ["--quiet", "hash", "--db", str(db)],
        ["--quiet", "plan", "--db", str(db), "--dest", str(dest)],
    ]

    for command in commands:
        assert main(command) == 0
        capsys.readouterr()

    assert main(["--quiet", "copy", "--db", str(db)]) == 0
    copy_payload = json.loads(capsys.readouterr().out)
    assert copy_payload["copied"] == 1
