"""Scope public student feedback and complaints to their school."""

import argparse
import os
import sys

from sqlalchemy import Index, inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import School, StudentComplaint, StudentFeedback


VERSION = "phase_42_public_feedback_school_scope_v1"
MODELS = (StudentFeedback, StudentComplaint)


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text(
                    "SELECT pg_advisory_xact_lock(hashtext(:lock_name)::bigint)"
                ), {"lock_name": VERSION})
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))
            school_id = connection.execute(text("SELECT id FROM schools ORDER BY id LIMIT 1")).scalar()
            if not school_id:
                raise RuntimeError("No school exists. Run the multi-school foundation first.")
            inspector = inspect(connection)
            for model in MODELS:
                table = model.__table__.name
                columns = {column["name"] for column in inspector.get_columns(table)}
                if "school_id" not in columns:
                    if connection.dialect.name == "mysql":
                        connection.exec_driver_sql(f"ALTER TABLE `{table}` ADD COLUMN school_id INTEGER NULL")
                    else:
                        connection.exec_driver_sql(f'ALTER TABLE "{table}" ADD COLUMN school_id INTEGER')
                inspector = inspect(connection)
                index_name = f"idx_{table}_school_id"
                indexes = {index.get("name") for index in inspector.get_indexes(table)}
                if index_name not in indexes:
                    Index(index_name, model.__table__.c.school_id).create(bind=connection, checkfirst=True)
                connection.execute(text(
                    f"UPDATE {table} SET school_id = "
                    f"(SELECT school_id FROM students WHERE students.id = {table}.student_id) "
                    "WHERE school_id IS NULL"
                ))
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
        return {"status": "applied", "version": VERSION, "school_id": school_id}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']} (school_id={result['school_id']})")


if __name__ == "__main__":
    main()
