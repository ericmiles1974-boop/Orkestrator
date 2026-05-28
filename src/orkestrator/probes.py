from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
import textwrap

from .artifacts import RunPaths, write_json, write_text
from .config import ProjectConfig
from .processes import run_process


def run_pre_codex_readonly_probe(*, config: ProjectConfig, run_paths: RunPaths, run_id: str) -> dict | None:
    """Collect independent read-only evidence for the Codex reviewer.

    The reviewer runs in a deliberately restricted Codex sandbox. This probe is
    executed by Orkestrator itself, from the operator's local process, and writes
    artifacts that Codex can inspect without receiving direct Railway/DB access.
    """
    probe_config = config.readonly_probe
    if not probe_config.enabled or not probe_config.run_before_codex:
        return None

    started_at = _now()
    checks: list[dict] = []
    artifacts: dict[str, str] = {}

    if probe_config.railway_status:
        railway = _run_railway_status_probe(config=config, run_paths=run_paths)
        checks.append(railway)
        artifacts.update(railway.get("artifacts", {}))

    if probe_config.db_snapshot:
        db = _run_db_snapshot_probe(config=config, run_paths=run_paths)
        checks.append(db)
        artifacts.update(db.get("artifacts", {}))

    if not checks:
        checks.append(
            {
                "id": "probe_config",
                "status": "SKIPPED",
                "summary": "Read-only probe is enabled, but no probe sources are enabled.",
                "artifacts": {},
            }
        )

    status = _aggregate_status(checks)
    manifest = {
        "schema_version": 1,
        "kind": "pre_codex_readonly_probe",
        "run_id": run_id,
        "project": config.project,
        "repo_path": str(config.repo_path),
        "started_at": started_at,
        "completed_at": _now(),
        "status": status,
        "checks": checks,
        "artifacts": artifacts,
        "reviewer_guidance": (
            "Use these artifacts as independent Orkestrator-collected evidence. "
            "Compare them against Claude's log and report mismatches. Do not try "
            "to obtain direct Railway/DB access from the Codex sandbox unless the "
            "operator explicitly changes the access policy."
        ),
    }
    manifest_path = run_paths.artifacts / "pre_codex_readonly_probe.json"
    artifacts["manifest"] = str(manifest_path)
    manifest["artifacts"] = artifacts
    write_json(manifest_path, manifest)
    return manifest


def _run_railway_status_probe(*, config: ProjectConfig, run_paths: RunPaths) -> dict:
    railway_path = shutil.which("railway")
    artifact_path = run_paths.artifacts / "railway_probe.json"
    if not railway_path:
        result = {
            "id": "railway_status",
            "status": "SKIPPED",
            "summary": "Railway CLI is not available in Orkestrator environment.",
            "artifacts": {"railway_probe": str(artifact_path)},
        }
        write_json(artifact_path, result)
        return result

    command = [railway_path, "status", "--json"]
    proc = run_process(command, cwd=config.repo_path, timeout=config.readonly_probe.timeout_seconds)
    if proc.exit_code != 0 and _looks_like_unsupported_json_flag(proc.stderr + proc.stdout):
        command = [railway_path, "status"]
        proc = run_process(command, cwd=config.repo_path, timeout=config.readonly_probe.timeout_seconds)

    status = "PASS" if proc.exit_code == 0 else "FAIL"
    result = {
        "id": "railway_status",
        "status": status,
        "summary": "Railway project status probe completed." if proc.exit_code == 0 else "Railway project status probe failed.",
        "command": _redact_command(command),
        "exit_code": proc.exit_code,
        "stdout_preview": _tail(proc.stdout, 6000),
        "stderr_preview": _tail(proc.stderr, 6000),
        "artifacts": {"railway_probe": str(artifact_path)},
    }
    write_json(artifact_path, result)
    return result


def _run_db_snapshot_probe(*, config: ProjectConfig, run_paths: RunPaths) -> dict:
    json_path = run_paths.artifacts / "db_readonly_snapshot.json"
    md_path = run_paths.artifacts / "db_readonly_snapshot.md"
    script_path = run_paths.artifacts / "db_readonly_probe_script.py"
    python = _resolve_probe_python(config)
    if not python:
        result = {
            "id": "db_readonly_snapshot",
            "status": "SKIPPED",
            "summary": "No Python executable found for DB snapshot probe.",
            "artifacts": {"db_readonly_snapshot": str(md_path), "db_readonly_snapshot_json": str(json_path)},
        }
        write_json(json_path, result)
        write_text(md_path, render_db_snapshot_markdown(result))
        return result

    write_text(script_path, DB_SNAPSHOT_SCRIPT)
    command = [str(python), str(script_path)]
    proc = run_process(command, cwd=config.repo_path, timeout=config.readonly_probe.timeout_seconds)

    parsed = _parse_probe_json(proc.stdout)
    if parsed is None:
        parsed = {
            "schema_version": 1,
            "status": "FAILED",
            "error": "DB snapshot helper did not return parseable JSON.",
            "stdout_preview": _tail(proc.stdout, 4000),
            "stderr_preview": _tail(proc.stderr, 4000),
        }
    if proc.exit_code != 0 and parsed.get("status") == "OK":
        parsed["status"] = "FAILED"
    parsed["command"] = _redact_command(command)
    parsed["exit_code"] = proc.exit_code
    parsed.setdefault("stderr_preview", _tail(proc.stderr, 4000))

    write_json(json_path, parsed)
    write_text(md_path, render_db_snapshot_markdown(parsed))

    status = "PASS" if parsed.get("status") == "OK" and proc.exit_code == 0 else "FAIL"
    if parsed.get("status") == "SKIPPED":
        status = "SKIPPED"
    return {
        "id": "db_readonly_snapshot",
        "status": status,
        "summary": _db_summary(parsed),
        "command": _redact_command(command),
        "exit_code": proc.exit_code,
        "artifacts": {
            "db_readonly_snapshot": str(md_path),
            "db_readonly_snapshot_json": str(json_path),
            "db_readonly_probe_script": str(script_path),
        },
    }


def render_db_snapshot_markdown(data: dict) -> str:
    status = data.get("status", "UNKNOWN")
    lines = [
        "# DB Read-only Snapshot",
        "",
        f"Status: `{status}`",
        f"Generated at: `{data.get('generated_at') or data.get('completed_at') or '-'}`",
        f"DB URL env present: `{data.get('db_url_env_present', '-')}`",
        f"DB host: `{data.get('db_host', '-')}`",
        f"Read-only transaction: `{data.get('transaction_read_only', '-')}`",
        "",
    ]
    if data.get("error"):
        lines.extend(["## Error", "", str(data["error"]), ""])
    if data.get("reason"):
        lines.extend(["## Reason", "", str(data["reason"]), ""])
    tables = data.get("tables")
    if isinstance(tables, dict) and tables:
        lines.extend(["## Table Counts", "", "| Table | Exists | Rows | Error |", "| --- | ---: | ---: | --- |"])
        for name, info in sorted(tables.items()):
            lines.append(
                f"| `{name}` | `{info.get('exists')}` | `{info.get('count', '-')}` | "
                f"{_md_cell(info.get('error', ''))} |"
            )
        lines.append("")
    query_blocks = data.get("queries")
    if isinstance(query_blocks, dict) and query_blocks:
        lines.append("## Query Snapshots")
        lines.append("")
        for name, block in query_blocks.items():
            rows = block.get("rows") if isinstance(block, dict) else None
            lines.append(f"### `{name}`")
            if isinstance(block, dict) and block.get("error"):
                lines.extend(["", f"Error: `{block.get('error')}`", ""])
                continue
            if not rows:
                lines.extend(["", "_No rows._", ""])
                continue
            columns = list(rows[0].keys())
            lines.append("")
            lines.append("| " + " | ".join(columns) + " |")
            lines.append("| " + " | ".join("---" for _ in columns) + " |")
            for row in rows[:10]:
                lines.append("| " + " | ".join(_md_cell(row.get(col)) for col in columns) + " |")
            lines.append("")
    if data.get("stderr_preview"):
        lines.extend(["## Stderr Preview", "", "```text", str(data["stderr_preview"]), "```", ""])
    lines.append(
        "_This artifact is produced by Orkestrator before Codex review. It is read-only evidence and does not authorize DB writes._"
    )
    return "\n".join(lines).rstrip() + "\n"


def _resolve_probe_python(config: ProjectConfig) -> Path | None:
    configured = Path(config.readonly_probe.python_executable)
    candidates = []
    if configured.is_absolute():
        candidates.append(configured)
    else:
        candidates.append(config.repo_path / configured)
    if sys.executable:
        candidates.append(Path(sys.executable))
    fallback = shutil.which("python3")
    if fallback:
        candidates.append(Path(fallback))
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _aggregate_status(checks: list[dict]) -> str:
    statuses = {str(check.get("status", "")).upper() for check in checks}
    if statuses and statuses <= {"PASS", "SKIPPED"} and "PASS" in statuses:
        return "OK"
    if statuses and statuses <= {"SKIPPED"}:
        return "SKIPPED"
    if "PASS" in statuses:
        return "PARTIAL"
    return "FAILED"


def _db_summary(data: dict) -> str:
    if data.get("status") == "OK":
        tables = data.get("tables") if isinstance(data.get("tables"), dict) else {}
        return f"DB read-only snapshot completed for {sum(1 for item in tables.values() if item.get('exists'))} tables."
    if data.get("status") == "SKIPPED":
        return str(data.get("reason") or "DB read-only snapshot skipped.")
    return str(data.get("error") or "DB read-only snapshot failed.")


def _parse_probe_json(text: str) -> dict | None:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _looks_like_unsupported_json_flag(text: str) -> bool:
    lowered = text.lower()
    return "--json" in lowered and ("unknown" in lowered or "unexpected" in lowered or "found argument" in lowered)


def _redact_command(command: list[str]) -> list[str]:
    redacted: list[str] = []
    for part in command:
        if "://" in part and "@" in part:
            redacted.append("<redacted-url>")
        else:
            redacted.append(part)
    return redacted


def _tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[-limit:]


def _md_cell(value) -> str:
    if value is None:
        return ""
    text = str(value).replace("\n", " ").replace("|", "\\|")
    if len(text) > 180:
        text = text[:177] + "..."
    return text


DB_SNAPSHOT_SCRIPT = textwrap.dedent(
    r'''
    from __future__ import annotations

    import json
    import os
    import sys
    from datetime import date, datetime
    from decimal import Decimal
    from urllib.parse import urlparse

    TABLES = [
        "articles",
        "improver_runs",
        "outcomes",
        "detector_runs",
        "analysis_jobs",
        "analysis_artifacts",
        "model_versions",
        "model_validation_runs",
        "forward_eval_runs",
        "forward_eval_rows",
        "admin_audit_log",
    ]

    QUERIES = {
        "active_models": """
            SELECT id, model_family, model_version, status, gate_verdict,
                   training_n, created_at, promoted_at
            FROM model_versions
            WHERE status = 'active'
            ORDER BY promoted_at DESC NULLS LAST, created_at DESC NULLS LAST, id DESC
            LIMIT 5
        """,
        "latest_model_versions": """
            SELECT id, model_family, model_version, status, gate_verdict,
                   training_n, created_at, promoted_at
            FROM model_versions
            ORDER BY created_at DESC NULLS LAST, id DESC
            LIMIT 10
        """,
        "analysis_jobs_by_status": """
            SELECT status, count(*) AS n, max(created_at) AS latest_created_at,
                   max(finished_at) AS latest_finished_at
            FROM analysis_jobs
            GROUP BY status
            ORDER BY status
        """,
        "latest_improver_runs": """
            SELECT run_id, article_id, article_format, readiness_score_v2,
                   predicted_pv_v2, readiness_v2_model_version,
                   readiness_v2_model_source, audited_at
            FROM improver_runs
            ORDER BY audited_at DESC NULLS LAST, run_id DESC
            LIMIT 10
        """,
        "latest_forward_eval_runs": """
            SELECT id, active_model_version, generated_at, outcome_source_total,
                   analyzed_rows, complete_feature_rows, missing_analysis_rows,
                   missing_feature_rows, scored_rows, spearman_rho, band_hit,
                   near_hit, created_at
            FROM forward_eval_runs
            ORDER BY created_at DESC NULLS LAST, id DESC
            LIMIT 5
        """,
        "latest_articles": """
            SELECT article_id, title_current, published_at, article_format,
                   created_at, updated_at
            FROM articles
            ORDER BY created_at DESC NULLS LAST, updated_at DESC NULLS LAST
            LIMIT 10
        """,
    }

    def default(obj):
        if isinstance(obj, (datetime, date)):
            return obj.isoformat()
        if isinstance(obj, Decimal):
            return float(obj)
        return str(obj)

    def rows(conn, sql):
        result = conn.execute(text(sql))
        return [dict(row._mapping) for row in result.fetchall()]

    db_url = os.environ.get("DATABASE_URL") or os.environ.get("RAILWAY_DATABASE_URL")
    base = {
        "schema_version": 1,
        "status": "SKIPPED",
        "generated_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "db_url_env_present": bool(db_url),
        "db_host": urlparse(db_url).hostname if db_url else None,
    }
    if not db_url:
        base["reason"] = "DATABASE_URL/RAILWAY_DATABASE_URL is not present in Orkestrator environment."
        print(json.dumps(base, default=default, sort_keys=True))
        sys.exit(0)

    try:
        from sqlalchemy import create_engine, text
    except Exception as exc:
        base.update({"status": "FAILED", "error": f"sqlalchemy import failed: {exc}"})
        print(json.dumps(base, default=default, sort_keys=True))
        sys.exit(1)

    try:
        engine = create_engine(db_url, pool_pre_ping=True)
        with engine.connect() as conn:
            tx = conn.begin()
            try:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                conn.execute(text("SET LOCAL statement_timeout = '15000ms'"))
                ro = conn.execute(text("SHOW transaction_read_only")).scalar()
                base["transaction_read_only"] = ro
                base["database"] = conn.execute(text("SELECT current_database()")).scalar()
                base["db_user"] = conn.execute(text("SELECT current_user")).scalar()

                table_info = {}
                for table_name in TABLES:
                    info = {"exists": False, "count": None}
                    try:
                        exists = conn.execute(text("SELECT to_regclass(:name)"), {"name": f"public.{table_name}"}).scalar()
                        info["exists"] = bool(exists)
                        if exists:
                            info["count"] = conn.execute(text(f"SELECT count(*) FROM {table_name}")).scalar()
                    except Exception as exc:
                        info["error"] = str(exc)
                    table_info[table_name] = info
                base["tables"] = table_info

                query_info = {}
                for name, sql in QUERIES.items():
                    try:
                        query_info[name] = {"rows": rows(conn, sql)}
                    except Exception as exc:
                        query_info[name] = {"error": str(exc), "rows": []}
                base["queries"] = query_info
                base["status"] = "OK"
            finally:
                tx.rollback()
    except Exception as exc:
        base.update({"status": "FAILED", "error": str(exc)})
        print(json.dumps(base, default=default, sort_keys=True))
        sys.exit(1)

    print(json.dumps(base, default=default, sort_keys=True))
    '''
).lstrip()
