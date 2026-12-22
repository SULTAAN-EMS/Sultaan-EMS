"""Add SSN-wide, configurable sticker reference-code settings."""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_67_ssn_reference_code_format_v1"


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

            columns = {column["name"] for column in inspect(connection).get_columns("ssn_organizations")}
            additions = {
                "reference_code_constant": "VARCHAR(30) NOT NULL DEFAULT 'SSN'",
                "reference_code_separator": "VARCHAR(3) NOT NULL DEFAULT '-'",
                "reference_code_mode": "VARCHAR(20) NOT NULL DEFAULT 'alphanumeric'",
                "reference_code_length": "INTEGER NOT NULL DEFAULT 4",
            }
            for name, definition in additions.items():
                if name not in columns:
                    connection.execute(text(f"ALTER TABLE ssn_organizations ADD COLUMN {name} {definition}"))

            connection.execute(text(
                "UPDATE ssn_organizations SET "
                "reference_code_constant = COALESCE(NULLIF(reference_code_constant, ''), 'SSN'), "
                "reference_code_separator = CASE WHEN reference_code_separator IN ('', '-', '/') "
                "THEN reference_code_separator ELSE '-' END, "
                "reference_code_mode = CASE WHEN reference_code_mode IN ('letters', 'numbers', 'alphanumeric') "
                "THEN reference_code_mode ELSE 'alphanumeric' END, "
                "reference_code_length = CASE WHEN reference_code_length BETWEEN 4 AND 20 "
                "THEN reference_code_length ELSE 4 END"
            ))

            dialect = connection.dialect.name
            statement = (
                "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP) ON CONFLICT (version) DO NOTHING"
                if dialect == "postgresql" else
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
                if dialect == "sqlite" else
                "INSERT IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
            )
            connection.execute(text(statement), {"version": VERSION})
    return {"status": "applied", "version": VERSION}


if __name__ == "__main__":
    print(upgrade())
