"""Canonicalise legacy SSN candidate level/class snapshots."""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy import inspect, text

from app import create_app, db
from app.ssn_exam_models import SsnExamCandidate
from app.ssn_import import normalise_level_class


VERSION = "phase_71_ssn_canonical_level_class_v1"


def upgrade():
    app = create_app()
    with app.app_context():
        inspector = inspect(db.engine)
        if not inspector.has_table("ssn_exam_candidates"):
            return {"status": "skipped", "reason": "ssn_exam_candidates table is missing"}

        db.session.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
        ))
        if db.session.execute(
            text("SELECT 1 FROM schema_migrations WHERE version = :version"),
            {"version": VERSION},
        ).first():
            db.session.rollback()
            return {"status": "already_applied", "version": VERSION}

        changed = 0
        for candidate in SsnExamCandidate.query.all():
            canonical_level, canonical_class = normalise_level_class(
                candidate.level_label,
                candidate.class_label,
            )
            if not canonical_level or not canonical_class:
                continue
            if (
                candidate.level_label != canonical_level
                or candidate.class_label != canonical_class
            ):
                candidate.level_label = canonical_level
                candidate.class_label = canonical_class
                changed += 1

        dialect = db.engine.dialect.name
        insert_version = (
            "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP) "
            "ON CONFLICT (version) DO NOTHING"
            if dialect == "postgresql" else
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
            if dialect == "sqlite" else
            "INSERT IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
        )
        db.session.execute(text(insert_version), {"version": VERSION})
        db.session.commit()
        return {"status": "applied", "version": VERSION, "changed": changed}


if __name__ == "__main__":
    print(upgrade())
