from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from . import __version__
from .core import copy_files, extract_metadata, hash_files, plan, report, scan, verify_files
from .db import connect, finish_run, init_db, start_run
from .progress import ProgressLogger


def _print(result: dict) -> None:
    print(json.dumps(result, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fotofolder")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--quiet", action="store_true", help="Suppress verbose progress logs on stderr.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init-db")
    p.add_argument("--db", required=True)

    p = sub.add_parser("scan")
    p.add_argument("--source", required=True)
    p.add_argument("--db", required=True)

    p = sub.add_parser("metadata")
    p.add_argument("--db", required=True)
    p.add_argument("--metadata-workers", type=int, default=2)

    p = sub.add_parser("hash")
    p.add_argument("--db", required=True)
    p.add_argument("--hash-workers", type=int, default=1)

    p = sub.add_parser("plan")
    p.add_argument("--db", required=True)
    p.add_argument("--dest", required=True)

    p = sub.add_parser("copy")
    p.add_argument("--db", required=True)
    p.add_argument("--copy-workers", type=int, default=1)

    p = sub.add_parser("verify")
    p.add_argument("--db", required=True)
    p.add_argument("--verify-workers", type=int, default=1)

    p = sub.add_parser("report")
    p.add_argument("--db", required=True)
    p.add_argument("--out", default="reports")

    p = sub.add_parser("run")
    p.add_argument("--source", required=True)
    p.add_argument("--dest", required=True)
    p.add_argument("--db", required=True)
    p.add_argument("--reports", default="reports")
    p.add_argument("--metadata-workers", type=int, default=2)
    p.add_argument("--hash-workers", type=int, default=1)
    p.add_argument("--copy-workers", type=int, default=1)
    p.add_argument("--verify-workers", type=int, default=1)
    p.add_argument("--dry-run", action="store_true", help="Stop after planning and reports.")
    return parser


def main(argv: list[str] | None = None) -> int:
    started = time.perf_counter()
    args = build_parser().parse_args(argv)
    logger = ProgressLogger(enabled=not args.quiet)
    logger.event("cli", "start", command=args.command, db=args.db)
    conn = connect(Path(args.db))
    run_id: int | None = None
    try:
        if args.command == "init-db":
            init_db(conn)
            _print({"initialized": args.db})
        elif args.command == "scan":
            _print(scan(conn, args.source, logger=logger))
        elif args.command == "metadata":
            _print(extract_metadata(conn, args.metadata_workers, logger=logger))
        elif args.command == "hash":
            _print(hash_files(conn, args.hash_workers, logger=logger))
        elif args.command == "plan":
            _print(plan(conn, args.dest, logger=logger))
        elif args.command == "copy":
            _print(copy_files(conn, args.copy_workers, logger=logger))
        elif args.command == "verify":
            _print(verify_files(conn, args.verify_workers, logger=logger))
        elif args.command == "report":
            _print(report(conn, args.out, logger=logger))
        elif args.command == "run":
            run_id = start_run(
                conn,
                args.command,
                source=args.source,
                dest=args.dest,
                reports_path=args.reports,
            )
            logger.event("cli", "run_created", run_id=run_id)
            result = {"run_id": run_id}
            result["scan"] = scan(conn, args.source, logger=logger, run_id=run_id)
            result["metadata"] = extract_metadata(conn, args.metadata_workers, logger=logger, run_id=run_id)
            result["hash"] = hash_files(conn, args.hash_workers, logger=logger, run_id=run_id)
            result["plan"] = plan(conn, args.dest, logger=logger, run_id=run_id)
            if not args.dry_run:
                result["copy"] = copy_files(conn, args.copy_workers, logger=logger, run_id=run_id)
                result["verify"] = verify_files(conn, args.verify_workers, logger=logger, run_id=run_id)
            else:
                logger.event("copy", "skip_phase", reason="--dry-run")
                logger.event("verify", "skip_phase", reason="--dry-run")
            result["report"] = report(conn, args.reports, logger=logger, run_id=run_id)
            _print(result)
        if run_id is not None:
            finish_run(conn, run_id, "complete")
        logger.event("cli", "complete", command=args.command, duration_s=f"{time.perf_counter() - started:.3f}")
        return 0
    except Exception:
        if run_id is not None:
            finish_run(conn, run_id, "error")
        logger.event("cli", "error", command=args.command, duration_s=f"{time.perf_counter() - started:.3f}")
        raise
    finally:
        conn.close()
