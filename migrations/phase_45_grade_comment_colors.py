"""Add an independent colour for grade comments such as ``Outstanding``."""

import argparse
import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_45_grade_comment_colors_v1"


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            dialect = connection.dialect.name
            inspector = inspect(connection)
            if inspector.has_table("grade_scales"):
                columns = {row["name"] for row in inspector.get_columns("grade_scales")}
                comment_color_was_added = "comment_color" not in columns
                if "comment_color" not in columns:
                    ddl = (
                        "ALTER TABLE grade_scales ADD COLUMN comment_color "
                        "VARCHAR(20) NOT NULL DEFAULT '#065f46'"
                    )
                    connection.execute(text(ddl))
                if comment_color_was_added:
                    connection.execute(text("UPDATE grade_scales SET comment_color = badge_color"))
                else:
                    connection.execute(text(
                        "UPDATE grade_scales SET comment_color = badge_color "
                        "WHERE comment_color IS NULL OR TRIM(comment_color) = ''"
                    ))

            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))
            if dialect == "sqlite":
                statement = (
                    "INSERT OR IGNORE INTO schema_migrations (version, applied_at) "
                    "VALUES (:version, CURRENT_TIMESTAMP)"
                )
            elif dialect in {"mysql", "mariadb"}:
                statement = (
                    "INSERT IGNORE INTO schema_migrations (version, applied_at) "
                    "VALUES (:version, CURRENT_TIMESTAMP)"
                )
            else:
                statement = (
                    "INSERT INTO schema_migrations (version, applied_at) "
                    "VALUES (:version, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (version) DO NOTHING"
                )
            connection.execute(text(statement), {"version": VERSION})

    return {"status": "applied", "version": VERSION}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']} ({result['status']})")


if __name__ == "__main__":
    main()
