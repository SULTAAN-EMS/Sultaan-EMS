"""Remove the year-scoped copies of the explicit core exam demo classes."""

import os
import sys

from sqlalchemy import bindparam, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_80_remove_year_exam_demo_classes_v1"
DEMO_NAMES = ("Analytics Demo A", "Analytics Demo B", "Analytics Demo C")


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
            statement = text(
                "DELETE FROM academic_year_classes WHERE name IN :names"
            ).bindparams(bindparam("names", expanding=True))
            connection.execute(statement, {"names": DEMO_NAMES})
            version_statement = (
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
                if connection.dialect.name == "sqlite"
                else "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP) ON CONFLICT (version) DO NOTHING"
            )
            connection.execute(text(version_statement), {"version": VERSION})
    return {"status": "applied", "version": VERSION}


if __name__ == "__main__":
    print(upgrade())
