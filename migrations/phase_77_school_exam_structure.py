"""Store submitted exam structure and other marks for paper details.

The columns are nullable so papers created before this migration remain valid.
No existing paper data is rewritten or removed.
"""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_77_school_exam_structure_v1"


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

            columns = {column["name"] for column in inspect(connection).get_columns("school_exam_submissions")}
            if "sections_json" not in columns:
                connection.execute(text("ALTER TABLE school_exam_submissions ADD COLUMN sections_json TEXT"))
            if "other_marks_json" not in columns:
                connection.execute(text("ALTER TABLE school_exam_submissions ADD COLUMN other_marks_json TEXT"))

            if connection.dialect.name == "sqlite":
                statement = (
                    "INSERT OR IGNORE INTO schema_migrations (version, applied_at) "
                    "VALUES (:version, CURRENT_TIMESTAMP)"
                )
            else:
                statement = (
                    "INSERT INTO schema_migrations (version, applied_at) "
                    "VALUES (:version, CURRENT_TIMESTAMP) ON CONFLICT (version) DO NOTHING"
                )
            connection.execute(text(statement), {"version": VERSION})

    return {"status": "applied", "version": VERSION}


if __name__ == "__main__":
    print(upgrade())
