import os
import subprocess
import sys
import time
from pathlib import Path

os.environ.setdefault("SENDFILE", "0")

from app import create_app
from app.startup_migrations import apply_teacher_result_report_migrations
from migrations.phase_66_ssn_reference_code_history import upgrade as make_ssn_reference_code_history
from migrations.phase_65_ssn_exam_teacher_scope import upgrade as make_ssn_exam_teacher_scope
from migrations.phase_67_ssn_reference_code_format import upgrade as make_ssn_reference_code_format
from migrations.phase_68_ssn_result_resubmission import upgrade as make_ssn_result_resubmission
from migrations.phase_69_ssn_import_dedupe import upgrade as make_ssn_import_dedupe
from migrations.phase_70_ssn_reference_code_backfill import upgrade as backfill_ssn_reference_codes
from migrations.phase_71_ssn_canonical_level_class import upgrade as canonicalize_ssn_level_class
from migrations.phase_72_ssn_multi_teacher_subject_assignments import upgrade as make_ssn_multi_teacher_subject_assignments
from migrations.phase_73_ssn_result_read_indexes import upgrade as make_ssn_result_read_indexes
from migrations.phase_75_school_exam_registry import upgrade as make_school_exam_registry
from migrations.phase_76_school_exam_portal_accounts import upgrade as make_school_exam_portal_accounts
from migrations.phase_77_school_exam_structure import upgrade as make_school_exam_structure
from migrations.phase_78_school_exam_scope_restrictions import upgrade as make_school_exam_scope_restrictions
from migrations.phase_79_remove_core_exam_demo_classes import upgrade as remove_core_exam_demo_classes
from migrations.phase_80_remove_year_exam_demo_classes import upgrade as remove_year_exam_demo_classes
from migrations.phase_83_repair_school_exam_assignment_levels import upgrade as repair_school_exam_assignment_levels

apply_teacher_result_report_migrations(os.getenv("DATABASE_URL"))
# The local SQLite process does not use the production migration chain, but it
# must still receive the additive SSN teacher-scope migration before serving.
make_ssn_exam_teacher_scope()
# Preserve every reference code so edits/deletions can never make an old code
# available for a different SSN candidate.
make_ssn_reference_code_history()
# Keep sticker reference-code rules in the SSN organization only.
make_ssn_reference_code_format()
# Keep one latest SSN result row while counting and auditing teacher revisions.
make_ssn_result_resubmission()
# Block repeated school imports with a durable content fingerprint.
make_ssn_import_dedupe()
# Backfill only missing current-code reservations; never change a candidate's
# existing code or remove historical reservations.
backfill_ssn_reference_codes()
# Keep every SSN candidate snapshot canonical: level is Dugsi Sare/Dugsi Dhexe,
# while Form 4/8aad remain class values. This is SSN-only data repair.
canonicalize_ssn_level_class()
# Allow several teachers to share one SSN subject and one teacher to receive
# several subject assignments without touching legacy teacher-result tables.
make_ssn_multi_teacher_subject_assignments()
# Keep the SSN review/control-center read path indexed as the result volume grows.
make_ssn_result_read_indexes()
# Taysiir core school-exam paper registry; independent from all SSN tables.
make_school_exam_registry()
# Reviewer and printer credentials are isolated from admin and invigilator
# sessions. Their nullable links keep existing paper history untouched.
make_school_exam_portal_accounts()
# Keep submitted sections and other marks available in the teacher detail view.
# The new columns are nullable so old papers remain unchanged.
make_school_exam_structure()
# Exact core teacher assignments and isolated reviewer scopes. This migration
# is additive and does not touch any SSN tables.
make_school_exam_scope_restrictions()
# Remove only the three explicit core exam UI-demo classes and their demo
# paper; this does not touch SSN or real teacher/student records.
remove_core_exam_demo_classes()
remove_year_exam_demo_classes()
# Keep the teacher exam registry's level label canonical: a class such as
# ``8aad B`` must never be exposed as the level after an old bridge mismatch.
repair_school_exam_assignment_levels()


def _ensure_playwright_chromium():
    """Install the managed browser used for pixel-accurate report captures.

    Render's Python image does not include a system Chrome binary. The marker
    and lock keep two Gunicorn workers from downloading the same browser at
    the same time during a restart.
    """
    try:
        import importlib.util
        if importlib.util.find_spec("playwright") is None:
            return
    except Exception:
        return

    cache_dir = Path(os.getenv("PLAYWRIGHT_BROWSERS_PATH") or Path.home() / ".cache" / "ms-playwright")
    cache_dir.mkdir(parents=True, exist_ok=True)
    marker = cache_dir / ".sultaan-chromium-ready"
    lock = cache_dir / ".sultaan-chromium-installing"
    if marker.exists():
        return

    acquired = False
    try:
        lock.touch(exist_ok=False)
        acquired = True
    except FileExistsError:
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and not marker.exists() and lock.exists():
            time.sleep(1)
        return

    try:
        subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            check=True,
            timeout=180,
        )
        marker.touch()
    except Exception:
        print("WARNING: Playwright Chromium could not be installed; report PNG fallback remains available.", flush=True)
    finally:
        if acquired:
            try:
                lock.unlink()
            except FileNotFoundError:
                pass


_ensure_playwright_chromium()

app = create_app()


def _development_watch_files():
    """Watch source, template, stylesheet, and script edits during local runs."""
    root = Path(__file__).resolve().parent / "app"
    watched_suffixes = {".py", ".html", ".jinja2", ".css", ".js", ".json"}
    return [
        str(path)
        for path in root.rglob("*")
        if path.is_file()
        and path.suffix.lower() in watched_suffixes
        and "__pycache__" not in path.parts
    ]

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=5000,
        debug=True,
        use_reloader=True,
        reloader_type="stat",
        extra_files=_development_watch_files(),
    )
