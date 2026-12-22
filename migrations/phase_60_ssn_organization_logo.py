"""Add the SSN organization logo used by every joint-exam portal."""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_60_ssn_organization_logo_v1"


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
            if "logo_path" not in columns:
                connection.execute(text("ALTER TABLE ssn_organizations ADD COLUMN logo_path VARCHAR(500)"))

            # Preserve an already-uploaded exam logo when upgrading existing
            # local or deployed data into the organization-level identity.
            connection.execute(text(
                "UPDATE ssn_organizations "
                "SET logo_path = ("
                "SELECT e.logo_path FROM ssn_joint_exams e "
                "WHERE e.organization_id = ssn_organizations.id "
                "AND e.logo_path IS NOT NULL AND e.logo_path <> '' "
                "ORDER BY e.created_at DESC LIMIT 1"
                ") "
                "WHERE (logo_path IS NULL OR logo_path = '') "
                "AND EXISTS ("
                "SELECT 1 FROM ssn_joint_exams e2 "
                "WHERE e2.organization_id = ssn_organizations.id "
                "AND e2.logo_path IS NOT NULL AND e2.logo_path <> ''"
                ")"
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
