"""Persist submitted exam-paper bytes for deployments with ephemeral disks."""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import SchoolExamSubmission


VERSION = "phase_81_school_exam_paper_storage_v1"


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))
            if connection.execute(
                text("SELECT 1 FROM schema_migrations WHERE version = :version"),
                {"version": VERSION},
            ).first():
                return {"status": "already_applied", "version": VERSION}

            inspector = inspect(connection)
            if not inspector.has_table("school_exam_submissions"):
                return {"status": "deferred", "version": VERSION}

            columns = {column["name"] for column in inspector.get_columns("school_exam_submissions")}
            if "file_blob" not in columns:
                blob_type = SchoolExamSubmission.__table__.c.file_blob.type.compile(
                    dialect=connection.dialect
                )
                connection.execute(text(
                    f"ALTER TABLE school_exam_submissions ADD COLUMN file_blob {blob_type}"
                ))

            statement = (
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) "
                "VALUES (:version, CURRENT_TIMESTAMP)"
                if connection.dialect.name == "sqlite"
                else "INSERT INTO schema_migrations (version, applied_at) "
                "VALUES (:version, CURRENT_TIMESTAMP) ON CONFLICT (version) DO NOTHING"
            )
            connection.execute(text(statement), {"version": VERSION})

    return {"status": "applied", "version": VERSION}


if __name__ == "__main__":
    print(upgrade())
