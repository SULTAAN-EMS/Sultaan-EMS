import os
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
