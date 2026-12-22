"""Create staff identity cards and their append-only report history."""

import argparse
import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_53_staff_id_cards_v1"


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
            dialect = connection.dialect.name
            id_type = "SERIAL PRIMARY KEY" if dialect == "postgresql" else "INTEGER PRIMARY KEY AUTOINCREMENT" if dialect == "sqlite" else "INTEGER PRIMARY KEY AUTO_INCREMENT"
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS staff_id_cards ("
                f"id {id_type}, token VARCHAR(120) NOT NULL UNIQUE, "
                "source_type VARCHAR(20) NOT NULL, source_id INTEGER, "
                "staff_code VARCHAR(80) NOT NULL, full_name VARCHAR(180) NOT NULL, "
                "arabic_name VARCHAR(180), role VARCHAR(100) NOT NULL DEFAULT 'Shaqaale', "
                "department VARCHAR(120), phone VARCHAR(40), email VARCHAR(120), "
                "address VARCHAR(255), photo_path VARCHAR(255), template_name VARCHAR(40) NOT NULL DEFAULT 'navy', "
                "status VARCHAR(20) NOT NULL DEFAULT 'Active', report_reason VARCHAR(80), "
                "report_notes TEXT, issue_date DATE NOT NULL, expiry_date DATE, "
                "created_by_id INTEGER, created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL, "
                "FOREIGN KEY(created_by_id) REFERENCES users(id) ON DELETE SET NULL)"
            ))
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS staff_id_card_reports ("
                f"id {id_type}, card_id INTEGER NOT NULL, status VARCHAR(20) NOT NULL, "
                "reason VARCHAR(80) NOT NULL, notes TEXT, created_by_id INTEGER, "
                "created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL, "
                "FOREIGN KEY(card_id) REFERENCES staff_id_cards(id) ON DELETE CASCADE, "
                "FOREIGN KEY(created_by_id) REFERENCES users(id) ON DELETE SET NULL)"
            ))
            inspector = inspect(connection)
            indexes = {item["name"] for item in inspector.get_indexes("staff_id_cards")}
            for name, columns in {
                "idx_staff_id_cards_source": "source_type, source_id",
                "idx_staff_id_cards_status": "status",
            }.items():
                if name not in indexes:
                    connection.execute(text(f"CREATE INDEX {name} ON staff_id_cards ({columns})"))
            dialect = connection.dialect.name
            statement = (
                "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP) "
                "ON CONFLICT (version) DO NOTHING" if dialect == "postgresql" else
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)" if dialect == "sqlite" else
                "INSERT IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
            )
            connection.execute(text(statement), {"version": VERSION})
    return {"status": "applied", "version": VERSION}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']} ({result['status']})")


if __name__ == "__main__":
    main()
