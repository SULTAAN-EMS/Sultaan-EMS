"""Create scoped visibility rules for the public Student Results Portal."""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_55_student_results_visibility_v1"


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
            id_type = (
                "SERIAL PRIMARY KEY" if dialect == "postgresql"
                else "INTEGER PRIMARY KEY AUTOINCREMENT" if dialect == "sqlite"
                else "INTEGER PRIMARY KEY AUTO_INCREMENT"
            )
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS student_results_visibility_rules ("
                f"id {id_type}, "
                "exam_id INTEGER, academic_year_id INTEGER, "
                "academic_year_level_id INTEGER, academic_year_class_id INTEGER, "
                "school_shift VARCHAR(20), is_open BOOLEAN NOT NULL DEFAULT TRUE, "
                "is_active BOOLEAN NOT NULL DEFAULT TRUE, created_by_id INTEGER, "
                "updated_by_id INTEGER, created_at TIMESTAMP NOT NULL, "
                "updated_at TIMESTAMP NOT NULL, "
                "FOREIGN KEY(exam_id) REFERENCES exams(id) ON DELETE CASCADE, "
                "FOREIGN KEY(academic_year_id) REFERENCES academic_years(id) ON DELETE CASCADE, "
                "FOREIGN KEY(academic_year_level_id) REFERENCES academic_year_levels(id) ON DELETE CASCADE, "
                "FOREIGN KEY(academic_year_class_id) REFERENCES academic_year_classes(id) ON DELETE CASCADE, "
                "FOREIGN KEY(created_by_id) REFERENCES users(id) ON DELETE SET NULL, "
                "FOREIGN KEY(updated_by_id) REFERENCES users(id) ON DELETE SET NULL)"
            ))
            inspector = inspect(connection)
            indexes = {item["name"] for item in inspector.get_indexes("student_results_visibility_rules")}
            for name, columns in {
                "idx_student_results_visibility_exam": "exam_id",
                "idx_student_results_visibility_year": "academic_year_id",
                "idx_student_results_visibility_level": "academic_year_level_id",
                "idx_student_results_visibility_class": "academic_year_class_id",
                "idx_student_results_visibility_shift": "school_shift",
                "idx_student_results_visibility_active": "is_active",
                "idx_student_results_visibility_exam_scope": (
                    "exam_id, academic_year_id, academic_year_level_id, "
                    "academic_year_class_id, school_shift, is_active"
                ),
            }.items():
                if name not in indexes:
                    connection.execute(text(
                        f"CREATE INDEX {name} ON student_results_visibility_rules ({columns})"
                    ))
            statement = (
                "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP) "
                "ON CONFLICT (version) DO NOTHING" if dialect == "postgresql" else
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)" if dialect == "sqlite" else
                "INSERT IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
            )
            connection.execute(text(statement), {"version": VERSION})
    return {"status": "applied", "version": VERSION}


if __name__ == "__main__":
    print(upgrade())
