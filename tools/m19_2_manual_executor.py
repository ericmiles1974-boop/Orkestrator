#!/usr/bin/env python3
"""Manual M19.2 executor prototype.

This tool exists for the controlled M19.2 recovery path where Claude Code
cannot run Python/DB commands from its sandbox. It creates an execution-grade
artifact package and, when explicitly requested, runs the allowlisted AI-Checker
outcome ingest and batch planner commands with captured stdout/stderr.

The same fixed command surface can later be wired into Orkestrator as a
slice-specific allowlisted executor.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_REPO = Path("/Users/eric/ai-content-checker")
DEFAULT_FULL_DATA = Path("/Users/eric/Downloads/Full_Data.csv")
DEFAULT_BS_CORPUS = Path("/Users/eric/Downloads/BS_Full_Corpus.csv")
DEFAULT_MART = DEFAULT_REPO / "REPORTS/model_feature_mart/20260522T215007Z/features.csv"
DEFAULT_OUTCOME_SOURCE = "brightside_full_data_m19_low_pv_expansion"
DEFAULT_IDEMPOTENCY_PREFIX = "m19-lowpv-expansion"
DEFAULT_EDITORIAL = "brightside"
PER_JOB_BUDGET_USD = 2.0


@dataclass(frozen=True)
class CsvRow:
    article_id: str
    pv: int | None


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def utc_stamp(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%SZ")


def iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def read_csv_ids(path: Path, id_col: str = "article_id") -> list[CsvRow]:
    rows: list[CsvRow] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            aid = (row.get(id_col) or "").strip()
            pv_raw = (row.get("Google Discover PageViews") or "").strip().replace(",", "")
            try:
                pv = int(float(pv_raw)) if pv_raw else None
            except ValueError:
                pv = None
            rows.append(CsvRow(article_id=aid, pv=pv))
    return rows


def read_mart_ids(path: Path) -> set[str]:
    ids: set[str] = set()
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            aid = (row.get("article_id") or "").strip()
            if aid:
                ids.add(aid)
    return ids


def pv_tier(pv: int | None) -> str:
    if pv is None:
        return "missing"
    if pv < 1000:
        return "lt_1k"
    if pv < 5000:
        return "1k_to_5k"
    if pv < 10000:
        return "5k_to_10k"
    if pv < 50000:
        return "10k_to_50k"
    if pv < 100000:
        return "50k_to_100k"
    return "gt_100k"


def git_value(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            text=True,
            capture_output=True,
        )
    except Exception:
        return "UNKNOWN"
    return result.stdout.strip()


def file_meta(path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {
        "path": str(path),
        "size_bytes": stat.st_size,
        "mtime_utc": iso(datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)),
    }


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def prepare_artifacts(
    *,
    repo: Path,
    output_dir: Path | None,
    full_data: Path,
    full_data_r2_key: str | None,
    bs_corpus: Path,
    mart: Path,
    outcome_source: str,
    idempotency_prefix: str,
    editorial: str,
) -> dict[str, Any]:
    now = utc_now()
    reports_root = repo / "REPORTS/model_evidence_m19"
    run_dir = output_dir or reports_root / utc_stamp(now)
    run_dir.mkdir(parents=True, exist_ok=True)

    full_data_source: dict[str, Any] = {"input_kind": "local"}
    if full_data_r2_key:
        key = normalize_r2_key(full_data_r2_key, repo=repo)
        target_name = Path(key).name or "Full_Data.csv"
        full_data = run_dir / target_name
        download_r2_object(repo=repo, key=key, target=full_data, run_dir=run_dir)
        full_data_source = {"input_kind": "r2", "r2_key": key}

    fd_rows = read_csv_ids(full_data)
    bs_rows = read_csv_ids(bs_corpus)
    mart_ids = read_mart_ids(mart)

    fd_ids = {row.article_id for row in fd_rows if row.article_id}
    bs_ids = {row.article_id for row in bs_rows if row.article_id}
    fd_pv_map = {row.article_id: row.pv for row in fd_rows if row.article_id}

    overlap = fd_ids & bs_ids
    fd_only = fd_ids - bs_ids
    bs_only = bs_ids - fd_ids
    fd_only_in_mart = fd_only & mart_ids
    fd_only_not_in_mart = fd_only - mart_ids

    fd_only_pv_tiers: Counter[str] = Counter()
    fd_only_low_pv_ids: list[str] = []
    mid_high_not_in_mart: list[str] = []
    for aid in sorted(fd_only):
        pv = fd_pv_map.get(aid)
        tier = pv_tier(pv)
        fd_only_pv_tiers[tier] += 1
        if pv is not None and pv < 10000:
            fd_only_low_pv_ids.append(aid)
            if aid not in mart_ids:
                continue
        if pv is not None and pv >= 10000 and aid not in mart_ids:
            mid_high_not_in_mart.append(aid)

    low_pv_not_in_mart = [aid for aid in fd_only_low_pv_ids if aid not in mart_ids]
    mid_high_target = max(50, int(len(low_pv_not_in_mart) * 0.20))
    mid_high_selected = mid_high_not_in_mart[:mid_high_target]
    selected_ids = sorted(set(low_pv_not_in_mart + mid_high_selected))

    selected_pv_tiers: Counter[str] = Counter()
    for aid in selected_ids:
        selected_pv_tiers[pv_tier(fd_pv_map.get(aid))] += 1

    repo_head = git_value(repo, "rev-parse", "HEAD")
    repo_status_short = git_value(repo, "status", "--short")
    created_at = iso(now)
    measured_at = created_at
    selected_count = len(selected_ids)
    estimated_cost = round(selected_count * PER_JOB_BUDGET_USD, 2)

    inventory = {
        "artifact_type": "m19_2_inventory_revalidation",
        "created_at": created_at,
        "slice": "M19.2",
        "mode": "EXACT_CSV_PARSER_EXECUTION",
        "repo": str(repo),
        "repo_head": repo_head,
        "repo_status_short": repo_status_short,
        "sources": {
            "full_data": {
                **file_meta(full_data),
                **full_data_source,
                "total_rows": len(fd_rows),
                "unique_ids": len(fd_ids),
                "duplicate_ids": len(fd_rows) - len(fd_ids),
            },
            "bs_full_corpus": {
                **file_meta(bs_corpus),
                "total_rows": len(bs_rows),
                "unique_ids": len(bs_ids),
                "duplicate_ids": len(bs_rows) - len(bs_ids),
            },
            "frozen_mart": {
                **file_meta(mart),
                "unique_ids": len(mart_ids),
            },
        },
        "cross_reference": {
            "overlap_fd_bs": len(overlap),
            "fd_only": len(fd_only),
            "bs_only": len(bs_only),
            "fd_only_in_mart": len(fd_only_in_mart),
            "fd_only_not_in_mart": len(fd_only_not_in_mart),
        },
        "fd_only_pv_tiers": dict(sorted(fd_only_pv_tiers.items())),
        "fd_only_low_pv_lt10k": len(fd_only_low_pv_ids),
        "low_pv_not_in_mart": len(low_pv_not_in_mart),
        "mid_high_not_in_mart": len(mid_high_not_in_mart),
    }

    selection = {
        "artifact_type": "m19_2_stratified_selection",
        "created_at": created_at,
        "slice": "M19.2",
        "outcome_source": outcome_source,
        "idempotency_prefix": idempotency_prefix,
        "editorial": editorial,
        "strategy": "all_low_pv_not_in_mart + 20pct_mid_high_for_stratification",
        "total_selected": selected_count,
        "low_pv_selected": len(low_pv_not_in_mart),
        "mid_high_selected": len(mid_high_selected),
        "mid_high_target_pct": "20%",
        "selected_pv_distribution": dict(sorted(selected_pv_tiers.items())),
        "estimated_cost_usd": estimated_cost,
        "per_job_cost_usd": PER_JOB_BUDGET_USD,
        "measured_at": measured_at,
    }

    pv_dist = {
        "artifact_type": "m19_2_pv_distribution",
        "created_at": created_at,
        "fd_only_pv_tiers": dict(sorted(fd_only_pv_tiers.items())),
        "selected_pv_tiers": dict(sorted(selected_pv_tiers.items())),
        "total_fd_only": len(fd_only),
        "total_selected": selected_count,
    }

    selected_ids_path = run_dir / "m19_2_selected_article_ids.csv"
    selected_outcomes_path = run_dir / "m19_2_selected_outcomes.csv"
    with selected_ids_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["article_id", "pv", "pv_tier", "source"])
        for aid in selected_ids:
            pv = fd_pv_map.get(aid)
            writer.writerow([aid, pv if pv is not None else "", pv_tier(pv), "Full_Data_only"])

    selected_set = set(selected_ids)
    with full_data.open("r", encoding="utf-8-sig", newline="") as fin:
        reader = csv.DictReader(fin)
        headers = list(reader.fieldnames or [])
        with selected_outcomes_path.open("w", encoding="utf-8", newline="") as fout:
            writer = csv.DictWriter(fout, fieldnames=headers)
            writer.writeheader()
            written = 0
            for row in reader:
                if (row.get("article_id") or "").strip() in selected_set:
                    writer.writerow(row)
                    written += 1

    if written != selected_count:
        raise RuntimeError(
            f"selected outcomes row count mismatch: selected={selected_count}, written={written}"
        )

    command_plan = build_command_plan(
        repo=repo,
        ai_python=repo / ".venv/bin/python",
        selected_outcomes=selected_outcomes_path,
        outcome_source=outcome_source,
        measured_at=measured_at,
        selected_count=selected_count,
        idempotency_prefix=idempotency_prefix,
        editorial=editorial,
    )

    side_effect_checklist = {
        "artifact_type": "m19_2_side_effect_checklist",
        "created_at": created_at,
        "slice": "M19.2",
        "status": "PREPARED_NOT_EXECUTED",
        "repo_mutations": "NO",
        "db_writes": "NO, unless execute is run with --apply",
        "analysis_jobs": "NO, unless execute is run with --commit-jobs",
        "r2_writes": "NO",
        "railway_deploy_or_env": "NO",
        "model_promotion": "NO",
        "baseline_promotion": "NO",
        "vendor_calls": "NO direct local vendor calls; committed jobs may later be processed by Railway worker",
        "selected_count": selected_count,
        "estimated_vendor_budget_usd_if_all_jobs_processed": estimated_cost,
        "command_plan_file": str(run_dir / "m19_2_command_log.json"),
    }

    write_json(run_dir / "m19_2_inventory_revalidation.json", inventory)
    write_json(run_dir / "m19_2_stratified_selection.json", selection)
    write_json(run_dir / "m19_2_pv_distribution.json", pv_dist)
    write_json(run_dir / "m19_2_side_effect_checklist.json", side_effect_checklist)
    write_json(run_dir / "m19_2_command_log.json", command_plan)
    write_runbook(run_dir, inventory, selection, side_effect_checklist, command_plan)

    return {
        "run_dir": str(run_dir),
        "created_at": created_at,
        "measured_at": measured_at,
        "selected_count": selected_count,
        "estimated_cost_usd": estimated_cost,
        "selected_outcomes_csv": str(selected_outcomes_path),
        "selected_ids_csv": str(selected_ids_path),
        "outcome_source": outcome_source,
        "idempotency_prefix": idempotency_prefix,
        "status": "PREPARED",
    }


def build_command_plan(
    *,
    repo: Path,
    ai_python: Path,
    selected_outcomes: Path,
    outcome_source: str,
    measured_at: str,
    selected_count: int,
    idempotency_prefix: str,
    editorial: str,
) -> dict[str, Any]:
    ingest_base = [
        str(ai_python),
        "scripts/ingest_outcome_csv.py",
        "--csv-path",
        str(selected_outcomes),
        "--editorial",
        editorial,
        "--source",
        outcome_source,
        "--measured-at",
        measured_at,
    ]
    batch_base = [
        str(ai_python),
        "scripts/batch_planner.py",
        "plan-batch",
        "--limit",
        str(selected_count),
        "--editorial",
        editorial,
        "--outcome-source",
        outcome_source,
        "--idempotency-prefix",
        idempotency_prefix,
    ]
    return {
        "artifact_type": "m19_2_command_log",
        "repo": str(repo),
        "selected_count": selected_count,
        "commands": [
            {"id": "db_probe_before", "argv": ["<generated_db_probe_script>"]},
            {"id": "ingest_dry_run", "argv": [*ingest_base, "--dry-run"]},
            {"id": "ingest_apply", "argv": [*ingest_base, "--replace-source", "--apply"]},
            {"id": "db_probe_after_ingest", "argv": ["<generated_db_probe_script>"]},
            {"id": "batch_dry_run", "argv": batch_base},
            {"id": "batch_commit", "argv": [*batch_base, "--commit", "--allow-large"]},
            {"id": "db_probe_after_batch", "argv": ["<generated_db_probe_script>"]},
        ],
    }


def normalize_r2_key(raw_key: str, *, repo: Path) -> str:
    key = raw_key.strip().lstrip("/")
    env = load_env(repo / ".env")
    bucket = (env.get("R2_BUCKET") or "").strip().strip("/")
    if bucket and key.startswith(bucket + "/"):
        key = key[len(bucket) + 1 :]
    return key


def download_r2_object(*, repo: Path, key: str, target: Path, run_dir: Path) -> None:
    env = load_env(repo / ".env")
    ai_python = repo / ".venv/bin/python"
    script = run_dir / "m19_2_download_r2_object.py"
    script.write_text(
        f"""from __future__ import annotations
import os
import sys
from pathlib import Path

repo = Path({str(repo)!r})
target = Path({str(target)!r})
key = {key!r}
sys.path.insert(0, str(repo / "service"))
sys.path.insert(0, str(repo / "src"))
sys.path.insert(0, str(repo / "scripts"))

from api.artifact_storage import r2_client_from_env

bucket = os.environ.get("R2_BUCKET")
client = r2_client_from_env(dict(os.environ))
if client is None or not bucket:
    raise SystemExit("R2 is not configured")
obj = client.get_object(Bucket=bucket, Key=key)
data = obj["Body"].read()
target.write_bytes(data)
print(f"downloaded {{len(data)}} bytes from s3://{{bucket}}/{{key}} to {{target}}")
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(ai_python), str(script)],
        cwd=str(repo),
        env=env,
        text=True,
        capture_output=True,
    )
    (run_dir / "r2_download_full_data.stdout.txt").write_text(result.stdout, encoding="utf-8")
    (run_dir / "r2_download_full_data.stderr.txt").write_text(result.stderr, encoding="utf-8")
    if result.returncode != 0:
        raise RuntimeError(
            "R2 download failed for "
            f"{key!r}; see {run_dir / 'r2_download_full_data.stderr.txt'}"
        )


def write_runbook(
    run_dir: Path,
    inventory: dict[str, Any],
    selection: dict[str, Any],
    checklist: dict[str, Any],
    command_plan: dict[str, Any],
) -> None:
    lines = [
        "# M19.2 Manual Execution Package",
        "",
        f"Created: `{inventory['created_at']}`",
        f"Repo head: `{inventory['repo_head']}`",
        f"Selected rows: `{selection['total_selected']}`",
        f"Outcome source: `{selection['outcome_source']}`",
        f"Idempotency prefix: `{selection['idempotency_prefix']}`",
        f"Estimated worker budget if all jobs process: `${selection['estimated_cost_usd']}`",
        "",
        "## Artifact Set",
        "",
        "- `m19_2_inventory_revalidation.json`",
        "- `m19_2_stratified_selection.json`",
        "- `m19_2_pv_distribution.json`",
        "- `m19_2_selected_article_ids.csv`",
        "- `m19_2_selected_outcomes.csv`",
        "- `m19_2_side_effect_checklist.json`",
        "- `m19_2_command_log.json`",
        "",
        "## Exact Commands",
        "",
    ]
    for item in command_plan["commands"]:
        argv = item["argv"]
        rendered = " ".join(shell_quote(str(part)) for part in argv)
        lines.append(f"- `{item['id']}`: `{rendered}`")
    lines.extend(
        [
            "",
            "## Side Effects",
            "",
            f"- DB writes: `{checklist['db_writes']}`",
            f"- Analysis jobs: `{checklist['analysis_jobs']}`",
            f"- R2 writes: `{checklist['r2_writes']}`",
            f"- Railway deploy/env: `{checklist['railway_deploy_or_env']}`",
            f"- Model promotion: `{checklist['model_promotion']}`",
            f"- Baseline promotion: `{checklist['baseline_promotion']}`",
            "",
        ]
    )
    (run_dir / "m19_2_runbook.md").write_text("\n".join(lines), encoding="utf-8")


def shell_quote(s: str) -> str:
    if not s:
        return "''"
    safe = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_@%+=:,./-")
    if all(ch in safe for ch in s):
        return s
    return "'" + s.replace("'", "'\"'\"'") + "'"


def load_env(env_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    if not env_path.exists():
        return env
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        env[key] = value
    if env.get("RAILWAY_DATABASE_URL") and not env.get("DATABASE_URL"):
        env["DATABASE_URL"] = env["RAILWAY_DATABASE_URL"]
    return env


def run_subprocess(
    *,
    command_id: str,
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    run_dir: Path,
    command_log: list[dict[str, Any]],
) -> int:
    started = utc_now()
    stdout_path = run_dir / f"{command_id}.stdout.txt"
    stderr_path = run_dir / f"{command_id}.stderr.txt"
    result = subprocess.run(
        argv,
        cwd=str(cwd),
        env=env,
        text=True,
        capture_output=True,
    )
    finished = utc_now()
    stdout_path.write_text(result.stdout, encoding="utf-8")
    stderr_path.write_text(result.stderr, encoding="utf-8")
    command_log.append(
        {
            "id": command_id,
            "argv": argv,
            "cwd": str(cwd),
            "started_at": iso(started),
            "finished_at": iso(finished),
            "exit_code": result.returncode,
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
        }
    )
    return result.returncode


def write_db_probe_script(run_dir: Path, outcome_source: str, idempotency_prefix: str) -> Path:
    script = run_dir / "m19_2_db_probe.py"
    prefix_like = idempotency_prefix + "-%"
    script.write_text(
        f"""from __future__ import annotations
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, text

outcome_source = {outcome_source!r}
prefix_like = {prefix_like!r}
run_dir = Path(__file__).resolve().parent
db_url = os.environ.get("DATABASE_URL") or os.environ.get("RAILWAY_DATABASE_URL")
if not db_url:
    raise SystemExit("Set DATABASE_URL")

engine = create_engine(db_url)
with engine.connect() as conn:
    outcome = conn.execute(text(\"\"\"
        SELECT
          COUNT(*) AS rows,
          COUNT(DISTINCT article_id) AS distinct_articles,
          MIN(measured_at) AS min_measured_at,
          MAX(measured_at) AS max_measured_at
        FROM outcomes
        WHERE source = :source
    \"\"\"), {{"source": outcome_source}}).mappings().first() or {{}}
    articles = conn.execute(text(\"\"\"
        SELECT
          COUNT(*) AS articles,
          SUM(CASE WHEN url IS NULL THEN 1 ELSE 0 END) AS missing_url,
          SUM(CASE WHEN EXISTS (
            SELECT 1 FROM improver_runs i WHERE i.article_id = a.article_id
          ) THEN 1 ELSE 0 END) AS analyzed,
          SUM(CASE WHEN EXISTS (
            SELECT 1 FROM analysis_jobs j
            WHERE j.article_id = a.article_id AND j.status IN ('queued', 'running')
          ) THEN 1 ELSE 0 END) AS active_job
        FROM articles a
        WHERE EXISTS (
          SELECT 1 FROM outcomes o
          WHERE o.article_id = a.article_id AND o.source = :source
        )
    \"\"\"), {{"source": outcome_source}}).mappings().first() or {{}}
    job_rows = conn.execute(text(\"\"\"
        SELECT status, COUNT(*) AS count
        FROM analysis_jobs
        WHERE idempotency_key LIKE :prefix
        GROUP BY status
        ORDER BY status
    \"\"\"), {{"prefix": prefix_like}}).mappings().all()
    job_total = conn.execute(text(\"\"\"
        SELECT COUNT(*) AS jobs, COUNT(DISTINCT article_id) AS distinct_articles
        FROM analysis_jobs
        WHERE idempotency_key LIKE :prefix
    \"\"\"), {{"prefix": prefix_like}}).mappings().first() or {{}}

def scalar_map(row):
    return {{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in dict(row).items()}}

payload = {{
    "artifact_type": "m19_2_db_queue_evidence",
    "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    "outcome_source": outcome_source,
    "idempotency_prefix_like": prefix_like,
    "outcomes": scalar_map(outcome),
    "articles_for_outcome_source": scalar_map(articles),
    "analysis_jobs_total": scalar_map(job_total),
    "analysis_jobs_by_status": [scalar_map(row) for row in job_rows],
}}
(run_dir / "m19_2_db_queue_evidence.json").write_text(json.dumps(payload, indent=2, sort_keys=True) + "\\n")
lines = [
    "# M19.2 DB Queue Evidence",
    "",
    f"Outcome source: `{{outcome_source}}`",
    f"Idempotency prefix: `{{prefix_like}}`",
    "",
    "## Outcomes",
    "",
    f"- Rows: `{{payload['outcomes'].get('rows')}}`",
    f"- Distinct articles: `{{payload['outcomes'].get('distinct_articles')}}`",
    "",
    "## Articles",
    "",
    f"- Source articles: `{{payload['articles_for_outcome_source'].get('articles')}}`",
    f"- Missing URL: `{{payload['articles_for_outcome_source'].get('missing_url')}}`",
    f"- Already analyzed: `{{payload['articles_for_outcome_source'].get('analyzed')}}`",
    f"- Active jobs: `{{payload['articles_for_outcome_source'].get('active_job')}}`",
    "",
    "## Analysis Jobs",
    "",
    f"- Jobs: `{{payload['analysis_jobs_total'].get('jobs')}}`",
    f"- Distinct articles: `{{payload['analysis_jobs_total'].get('distinct_articles')}}`",
]
for row in payload["analysis_jobs_by_status"]:
    lines.append(f"- {{row.get('status')}}: `{{row.get('count')}}`")
(run_dir / "m19_2_db_queue_evidence.md").write_text("\\n".join(lines) + "\\n")
print(json.dumps(payload, indent=2, sort_keys=True))
engine.dispose()
""",
        encoding="utf-8",
    )
    return script


def execute_db_steps(
    *,
    repo: Path,
    run_dir: Path,
    apply_ingest: bool,
    commit_jobs: bool,
    stop_after_dry_run: bool,
) -> dict[str, Any]:
    selection_path = run_dir / "m19_2_stratified_selection.json"
    selection = json.loads(selection_path.read_text(encoding="utf-8"))
    outcome_source = selection["outcome_source"]
    idempotency_prefix = selection["idempotency_prefix"]
    editorial = selection["editorial"]
    measured_at = selection["measured_at"]
    selected_count = int(selection["total_selected"])
    selected_outcomes = run_dir / "m19_2_selected_outcomes.csv"
    ai_python = repo / ".venv/bin/python"
    env = load_env(repo / ".env")
    db_probe = write_db_probe_script(run_dir, outcome_source, idempotency_prefix)

    command_log: list[dict[str, Any]] = []
    failures: list[str] = []

    def run_or_stop(command_id: str, argv: list[str]) -> bool:
        code = run_subprocess(
            command_id=command_id,
            argv=argv,
            cwd=repo,
            env=env,
            run_dir=run_dir,
            command_log=command_log,
        )
        if code != 0:
            failures.append(command_id)
            return False
        return True

    ingest_base = [
        str(ai_python),
        "scripts/ingest_outcome_csv.py",
        "--csv-path",
        str(selected_outcomes),
        "--editorial",
        editorial,
        "--source",
        outcome_source,
        "--measured-at",
        measured_at,
    ]
    batch_base = [
        str(ai_python),
        "scripts/batch_planner.py",
        "plan-batch",
        "--limit",
        str(selected_count),
        "--editorial",
        editorial,
        "--outcome-source",
        outcome_source,
        "--idempotency-prefix",
        idempotency_prefix,
    ]

    steps: list[tuple[str, list[str]]] = [
        ("db_probe_before", [str(ai_python), str(db_probe)]),
        ("ingest_dry_run", [*ingest_base, "--dry-run"]),
    ]
    if apply_ingest and not stop_after_dry_run:
        steps.extend(
            [
                ("ingest_apply", [*ingest_base, "--replace-source", "--apply"]),
                ("db_probe_after_ingest", [str(ai_python), str(db_probe)]),
                ("batch_dry_run", batch_base),
            ]
        )
        if commit_jobs:
            steps.extend(
                [
                    ("batch_commit", [*batch_base, "--commit", "--allow-large"]),
                    ("db_probe_after_batch", [str(ai_python), str(db_probe)]),
                ]
            )
    elif not stop_after_dry_run:
        steps.extend(
            [
                ("db_probe_after_dry_run", [str(ai_python), str(db_probe)]),
                ("batch_dry_run", batch_base),
            ]
        )

    for command_id, argv in steps:
        if not run_or_stop(command_id, argv):
            break

    status = "FAILED" if failures else "EXECUTED"
    side_effects = {
        "artifact_type": "m19_2_side_effect_checklist",
        "created_at": iso(utc_now()),
        "slice": "M19.2",
        "status": status,
        "repo_mutations": "NO",
        "db_writes": "YES outcomes replace/apply" if apply_ingest and "ingest_apply" not in failures and not stop_after_dry_run else "NO",
        "analysis_jobs": "YES committed" if commit_jobs and "batch_commit" not in failures and not stop_after_dry_run else "NO",
        "r2_writes": "NO",
        "railway_deploy_or_env": "NO",
        "model_promotion": "NO",
        "baseline_promotion": "NO",
        "vendor_calls": "NO direct local vendor calls; committed jobs may later be processed by Railway worker",
        "selected_count": selected_count,
        "failed_steps": failures,
    }
    write_json(run_dir / "m19_2_command_execution_log.json", command_log)
    write_json(run_dir / "m19_2_side_effect_checklist.json", side_effects)
    return {
        "status": status,
        "run_dir": str(run_dir),
        "failed_steps": failures,
        "commands_run": [entry["id"] for entry in command_log],
        "apply_ingest": apply_ingest,
        "commit_jobs": commit_jobs,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manual M19.2 execution runner.")
    parser.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--full-data", type=Path, default=DEFAULT_FULL_DATA)
    parser.add_argument(
        "--full-data-r2-key",
        default=None,
        help=(
            "R2 object key for Full_Data CSV. Accepts either "
            "ai-checker/... or bucket/key form such as artimprover/ai-checker/..."
        ),
    )
    parser.add_argument("--bs-corpus", type=Path, default=DEFAULT_BS_CORPUS)
    parser.add_argument("--mart", type=Path, default=DEFAULT_MART)
    parser.add_argument("--outcome-source", default=DEFAULT_OUTCOME_SOURCE)
    parser.add_argument("--idempotency-prefix", default=DEFAULT_IDEMPOTENCY_PREFIX)
    parser.add_argument("--editorial", default=DEFAULT_EDITORIAL)
    parser.add_argument("--execute-db", action="store_true")
    parser.add_argument("--apply", action="store_true", help="Run outcome ingest --apply.")
    parser.add_argument("--commit-jobs", action="store_true", help="Run batch planner --commit --allow-large.")
    parser.add_argument("--stop-after-dry-run", action="store_true")
    args = parser.parse_args(argv)

    prepared = prepare_artifacts(
        repo=args.repo,
        output_dir=args.output_dir,
        full_data=args.full_data,
        full_data_r2_key=args.full_data_r2_key,
        bs_corpus=args.bs_corpus,
        mart=args.mart,
        outcome_source=args.outcome_source,
        idempotency_prefix=args.idempotency_prefix,
        editorial=args.editorial,
    )
    result: dict[str, Any] = {"prepared": prepared}
    if args.execute_db:
        result["execution"] = execute_db_steps(
            repo=args.repo,
            run_dir=Path(prepared["run_dir"]),
            apply_ingest=args.apply,
            commit_jobs=args.commit_jobs,
            stop_after_dry_run=args.stop_after_dry_run,
        )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 1 if result.get("execution", {}).get("status") == "FAILED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
