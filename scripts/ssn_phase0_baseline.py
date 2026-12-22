"""Create a non-destructive Phase 0 baseline for the SSN workspace project.

The generated backup deliberately excludes .env and other credentials. It is
intended to make a future SSN rollback auditable without changing the current
Taysiir database or application state.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, inspect, select


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
DB_PATH = ROOT / "instance" / "visual_review.db"
BACKUP_ROOT = ROOT / "backups" / "ssn-phase0"

CORE_TABLES = (
    "users",
    "students",
    "exams",
    "results",
    "academic_years",
    "academic_levels",
    "academic_classes",
    "subjects",
    "exam_halls",
    "exam_hall_versions",
    "seat_mixer_assignments",
    "attendance_records",
    "teachers",
    "teacher_result_assignments",
)
SSN_TABLES = (
    "ssn_organizations",
    "ssn_schools",
    "ssn_joint_exams",
    "ssn_exam_schools",
    "ssn_school_accounts",
    "ssn_candidate_import_batches",
    "ssn_exam_candidates",
    "ssn_exam_subjects",
    "ssn_candidate_papers",
    "ssn_candidate_core_maps",
    "ssn_core_integrations",
    "ssn_exam_halls",
    "ssn_seat_assignments",
    "ssn_candidate_results",
    "ssn_result_change_requests",
    "ssn_audit_events",
    "ssn_admission_cards",
)


def run(command: list[str]) -> str:
    result = subprocess.run(
        command,
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return (result.stdout or result.stderr).strip()


def sha256(path: Path) -> str | None:
    if not path.exists():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def backup_sqlite_database(source: Path, target: Path) -> None:
    """Create a consistent SQLite snapshot, including any active WAL pages."""
    if not source.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    source_connection = sqlite3.connect(str(source), timeout=30)
    target_connection = sqlite3.connect(str(target), timeout=30)
    try:
        source_connection.backup(target_connection)
        target_connection.commit()
    finally:
        target_connection.close()
        source_connection.close()


def source_files() -> list[Path]:
    excluded = {".git", ".venv", "instance", "backups", "tmp", "output", "__pycache__"}
    excluded_suffixes = {".log", ".db", ".pyc"}
    files = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in excluded for part in path.relative_to(ROOT).parts):
            continue
        if path.name.startswith(".env") or path.suffix.lower() in excluded_suffixes:
            continue
        files.append(path)
    return sorted(files)


def database_inventory(app) -> dict:
    inspector = inspect(app.extensions["sqlalchemy"].engine)
    table_names = sorted(inspector.get_table_names())
    counts = {}
    from app import db

    for table_name in CORE_TABLES + SSN_TABLES:
        if table_name not in table_names:
            counts[table_name] = None
            continue
        table = db.metadata.tables[table_name]
        counts[table_name] = int(db.session.execute(select(func.count()).select_from(table)).scalar_one())
    return {
        "dialect": app.extensions["sqlalchemy"].engine.dialect.name,
        "table_count": len(table_names),
        "tables": table_names,
        "selected_row_counts": counts,
    }


def route_inventory(app) -> list[dict]:
    rows = []
    for rule in sorted(app.url_map.iter_rules(), key=lambda item: (item.rule, item.endpoint)):
        rows.append({
            "rule": rule.rule,
            "endpoint": rule.endpoint,
            "methods": sorted(rule.methods - {"HEAD", "OPTIONS"}),
        })
    return rows


def write_report(target: Path, manifest: dict) -> None:
    counts = manifest["database"]["selected_row_counts"]
    ssn_routes = [row for row in manifest["routes"] if "ssn" in row["rule"] or "seat-mixer" in row["rule"]]
    core_routes = [row for row in manifest["routes"] if any(token in row["rule"] for token in ("advanced-results", "attendance", "teacher"))]
    lines = [
        "# SSN Phase 0 Baseline",
        "",
        f"- Created (UTC): `{manifest['created_at_utc']}`",
        f"- Git branch: `{manifest['git']['branch']}`",
        f"- Git commit at baseline: `{manifest['git']['commit']}`",
        f"- Database dialect: `{manifest['database']['dialect']}`",
        f"- Database SHA-256: `{manifest['database_backup']['sha256']}`",
        "",
        "## Core Taysiir Counts",
        "",
    ]
    for name in CORE_TABLES:
        lines.append(f"- `{name}`: `{counts.get(name)}`")
    lines.extend(["", "## SSN Counts", ""])
    for name in SSN_TABLES:
        lines.append(f"- `{name}`: `{counts.get(name)}`")
    lines.extend([
        "",
        "## SSN/Integration Routes",
        "",
    ])
    for row in ssn_routes:
        lines.append(f"- `{row['rule']}` · `{row['endpoint']}` · `{', '.join(row['methods'])}`")
    lines.extend([
        "",
        "## Core Regression Route Sample",
        "",
    ])
    for row in core_routes[:80]:
        lines.append(f"- `{row['rule']}` · `{row['endpoint']}`")
    lines.extend([
        "",
        "## Recovery",
        "",
        "1. Stop the local or deployed application before restoring files.",
        "2. Preserve the current database before any restore attempt.",
        "3. Restore `instance/visual_review.db` from the database backup recorded in `manifest.json`.",
        "4. Restore the source archive only into a clean recovery checkout; do not overwrite unrelated user changes.",
        "5. Run `python -m unittest test_ssn_phase0_regression.py` and the normal smoke checks.",
        "6. Only after verification, re-enable the application.",
        "",
        "The `.env` file and credentials are intentionally excluded from the archive.",
    ])
    (target / "baseline.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = BACKUP_ROOT / stamp
    target.mkdir(parents=True, exist_ok=False)

    database_backup = target / "database" / DB_PATH.name
    database_backup.parent.mkdir(parents=True, exist_ok=True)
    backup_sqlite_database(DB_PATH, database_backup)

    source_archive = target / "source-without-secrets.zip"
    with zipfile.ZipFile(source_archive, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in source_files():
            archive.write(path, path.relative_to(ROOT).as_posix())

    from app import create_app

    app = create_app()
    with app.app_context():
        manifest = {
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "root": str(ROOT),
            "git": {
                "branch": run(["git", "branch", "--show-current"]),
                "commit": run(["git", "log", "-1", "--format=%H"]),
                "commit_subject": run(["git", "log", "-1", "--format=%s"]),
                "status_short": run(["git", "status", "--short"]),
            },
            "database": database_inventory(app),
            "database_backup": {
                "path": str(database_backup.relative_to(ROOT)),
                "sha256": sha256(database_backup),
                "bytes": database_backup.stat().st_size if database_backup.exists() else 0,
            },
            "source_backup": {
                "path": str(source_archive.relative_to(ROOT)),
                "sha256": sha256(source_archive),
                "bytes": source_archive.stat().st_size,
            },
            "routes": route_inventory(app),
        }

    (target / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    write_report(target, manifest)
    print(json.dumps({
        "status": "created",
        "backup_dir": str(target),
        "database_backup": str(database_backup),
        "source_backup": str(source_archive),
        "database_sha256": manifest["database_backup"]["sha256"],
        "core_counts": {name: manifest["database"]["selected_row_counts"].get(name) for name in CORE_TABLES},
        "ssn_counts": {name: manifest["database"]["selected_row_counts"].get(name) for name in SSN_TABLES},
        "route_count": len(manifest["routes"]),
    }, indent=2))


if __name__ == "__main__":
    main()
