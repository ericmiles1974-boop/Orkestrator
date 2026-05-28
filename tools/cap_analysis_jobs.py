#!/usr/bin/env python3
"""Cap a scoped analysis_jobs batch by cancelling queued jobs past N.

This is intentionally narrow and DB-scoped. It only touches `analysis_jobs`
rows whose `idempotency_key` starts with the provided prefix, keeps the first
N rows ordered by job id, and updates only rows still in `queued` status.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys


def load_env(path: Path) -> dict[str, str]:
    env = dict(os.environ)
    if path.exists():
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip("'").strip('"')
    if env.get("RAILWAY_DATABASE_URL") and not env.get("DATABASE_URL"):
        env["DATABASE_URL"] = env["RAILWAY_DATABASE_URL"]
    return env


def utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--keep", type=int, required=True)
    parser.add_argument("--artifact-dir", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    repo = Path(args.repo).expanduser().resolve()
    artifact_dir = Path(args.artifact_dir).expanduser().resolve()
    artifact_dir.mkdir(parents=True, exist_ok=True)

    env = load_env(repo / ".env")
    db_url = env.get("DATABASE_URL") or env.get("RAILWAY_DATABASE_URL")
    if not db_url:
        raise SystemExit("Set DATABASE_URL")

    sys.path.insert(0, str(repo / "service"))
    sys.path.insert(0, str(repo / "src"))
    sys.path.insert(0, str(repo / "scripts"))
    from sqlalchemy import create_engine, text  # noqa: PLC0415

    prefix_like = args.prefix.rstrip("-") + "-%"
    engine = create_engine(db_url)
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                """
                SELECT id, article_id, status, idempotency_key, created_at
                FROM analysis_jobs
                WHERE idempotency_key LIKE :prefix
                ORDER BY id ASC
                """
            ),
            {"prefix": prefix_like},
        ).mappings().all()

        keep_ids = {int(row["id"]) for row in rows[: args.keep]}
        cancel_candidates = [
            dict(row)
            for row in rows[args.keep :]
            if str(row["status"]) == "queued"
        ]
        cancelled_ids: list[int] = []
        if args.apply and cancel_candidates:
            cancelled = conn.execute(
                text(
                    """
                    UPDATE analysis_jobs
                    SET status = 'cancelled',
                        finished_at = now(),
                        error_code = 'operator_batch_cap',
                        error_message = :message
                    WHERE id = ANY(:ids)
                      AND status = 'queued'
                    RETURNING id
                    """
                ),
                {
                    "ids": [int(row["id"]) for row in cancel_candidates],
                    "message": f"Operator capped {args.prefix} at first {args.keep} jobs before model review.",
                },
            ).scalars().all()
            cancelled_ids = [int(job_id) for job_id in cancelled]

        by_status: dict[str, int] = {}
        after_rows = conn.execute(
            text(
                """
                SELECT status, COUNT(*) AS count
                FROM analysis_jobs
                WHERE idempotency_key LIKE :prefix
                GROUP BY status
                ORDER BY status
                """
            ),
            {"prefix": prefix_like},
        ).mappings().all()
        for row in after_rows:
            by_status[str(row["status"])] = int(row["count"])

    payload = {
        "artifact_type": "analysis_jobs_cap",
        "created_at": utc(),
        "prefix": args.prefix,
        "prefix_like": prefix_like,
        "keep": args.keep,
        "apply": bool(args.apply),
        "total_matching_jobs": len(rows),
        "kept_job_count": len(keep_ids),
        "cancel_candidate_count": len(cancel_candidates),
        "cancelled_count": len(cancelled_ids),
        "cancelled_ids": cancelled_ids,
        "post_status_counts": by_status,
        "policy": "keep first N jobs by id; cancel only queued jobs after N; do not touch done/running/failed/cancelled",
    }
    out_json = artifact_dir / f"analysis_jobs_cap_{args.prefix}_{args.keep}.json"
    out_md = artifact_dir / f"analysis_jobs_cap_{args.prefix}_{args.keep}.md"
    out_json.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    out_md.write_text(
        "\n".join(
            [
                f"# Analysis Jobs Cap: {args.prefix}",
                "",
                f"Created: `{payload['created_at']}`",
                f"Mode: `{'APPLY' if args.apply else 'DRY_RUN'}`",
                f"Keep first jobs: `{args.keep}`",
                f"Total matching jobs: `{payload['total_matching_jobs']}`",
                f"Cancel candidates: `{payload['cancel_candidate_count']}`",
                f"Cancelled: `{payload['cancelled_count']}`",
                "",
                "## Post Status Counts",
                "",
                *[f"- `{k}`: `{v}`" for k, v in sorted(by_status.items())],
                "",
            ]
        ),
        encoding="utf-8",
    )
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
