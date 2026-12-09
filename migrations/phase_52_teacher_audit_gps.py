"""Add browser GPS evidence fields to teacher audit events."""

import argparse
import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_52_teacher_audit_gps_v1"
TABLE = "teacher_audit_events"


def _add_column(connection, name, definition):
    columns = {column["name"] for column in inspect(connection).get_columns(TABLE)}
    if name not in columns:
        connection.execute(text(f"ALTER TABLE {TABLE} ADD COLUMN {name} {definition}"))


def _record_version(connection):
    dialect = connection.dialect.name
    if dialect == "postgresql":
        statement = "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP) ON CONFLICT (version) DO NOTHING"
    elif dialect == "sqlite":
        statement = "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
    else:
        statement = "INSERT IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
    connection.execute(text(statement), {"version": VERSION})


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            if not inspect(connection).has_table(TABLE):
                raise RuntimeError(f"Required table is missing before migration: {TABLE}")
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))
            if connection.execute(
                text("SELECT 1 FROM schema_migrations WHERE version = :version"),
                {"version": VERSION},
            ).first():
                return {"status": "already_applied", "version": VERSION}
            dialect = connection.dialect.name
            number_type = "DOUBLE PRECISION" if dialect == "postgresql" else "DOUBLE" if dialect in {"mysql", "mariadb"} else "FLOAT"
            _add_column(connection, "gps_status", "VARCHAR(20) NULL")
            _add_column(connection, "gps_latitude", f"{number_type} NULL")
            _add_column(connection, "gps_longitude", f"{number_type} NULL")
            _add_column(connection, "gps_accuracy_m", f"{number_type} NULL")
            _add_column(connection, "gps_captured_at", "TIMESTAMP NULL")
            _add_column(connection, "gps_source", "VARCHAR(24) NULL")
            indexes = {index["name"] for index in inspect(connection).get_indexes(TABLE)}
            index_name = "idx_teacher_audit_event_teacher_session_time"
            if index_name not in indexes:
                connection.execute(text(
                    f"CREATE INDEX {index_name} ON {TABLE} (teacher_id, session_id, created_at)"
                ))
            _record_version(connection)
    return {"status": "applied", "version": VERSION}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']} ({result['status']})")


if __name__ == "__main__":
    main()
