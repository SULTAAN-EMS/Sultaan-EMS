"""Add admin-controlled school serial IDs for SSN candidates."""

import os
import re
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_61_ssn_school_student_ids_v1"


def _derived_prefix(name, fallback):
    words = re.findall(r"[A-Za-z0-9]+", str(name or ""))
    acronym = "".join(word[0] for word in words).upper()
    if 2 <= len(acronym) <= 12:
        return acronym
    cleaned = re.sub(r"[^A-Za-z0-9]", "", str(fallback or "")).upper()
    return (cleaned[:12] or "SCH")


def _format_id(prefix, separator, padding, serial):
    return f"{prefix}{separator}{serial:0{padding}d}"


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

            school_columns = {column["name"] for column in inspect(connection).get_columns("ssn_schools")}
            if "student_id_prefix" not in school_columns:
                connection.execute(text(
                    "ALTER TABLE ssn_schools ADD COLUMN student_id_prefix VARCHAR(30) NOT NULL DEFAULT ''"
                ))
            if "student_id_separator" not in school_columns:
                connection.execute(text(
                    "ALTER TABLE ssn_schools ADD COLUMN student_id_separator VARCHAR(3) NOT NULL DEFAULT '-'"
                ))
            if "student_id_padding" not in school_columns:
                connection.execute(text(
                    "ALTER TABLE ssn_schools ADD COLUMN student_id_padding INTEGER NOT NULL DEFAULT 3"
                ))

            candidate_columns = {column["name"] for column in inspect(connection).get_columns("ssn_exam_candidates")}
            if "school_student_id" not in candidate_columns:
                connection.execute(text(
                    "ALTER TABLE ssn_exam_candidates ADD COLUMN school_student_id VARCHAR(80)"
                ))
            if "school_student_serial" not in candidate_columns:
                connection.execute(text(
                    "ALTER TABLE ssn_exam_candidates ADD COLUMN school_student_serial INTEGER"
                ))

            schools = connection.execute(text(
                "SELECT id, name, code, student_id_prefix, student_id_separator, student_id_padding "
                "FROM ssn_schools"
            )).mappings().all()
            school_config = {}
            for school in schools:
                prefix = (school["student_id_prefix"] or "").strip().upper()
                if not prefix:
                    prefix = _derived_prefix(school["name"], school["code"])
                    connection.execute(
                        text("UPDATE ssn_schools SET student_id_prefix = :prefix WHERE id = :id"),
                        {"prefix": prefix, "id": school["id"]},
                    )
                separator = school["student_id_separator"] if school["student_id_separator"] in {"", "-", "/"} else "-"
                padding = int(school["student_id_padding"] or 3)
                padding = min(max(padding, 1), 6)
                school_config[school["id"]] = (prefix, separator, padding)

            candidates = connection.execute(text(
                "SELECT id, exam_school_id, school_id, school_student_serial, school_student_id "
                "FROM ssn_exam_candidates ORDER BY exam_school_id, id"
            )).mappings().all()
            used = {}
            for candidate in candidates:
                group = candidate["exam_school_id"]
                used.setdefault(group, set())
                if candidate["school_student_serial"] is not None:
                    used[group].add(int(candidate["school_student_serial"]))

            for candidate in candidates:
                if candidate["school_student_serial"] is not None and candidate["school_student_id"]:
                    continue
                prefix, separator, padding = school_config.get(candidate["school_id"], ("SCH", "-", 3))
                serial = int(candidate["school_student_serial"] or 0)
                if serial <= 0:
                    serial = 1
                    while serial in used[candidate["exam_school_id"]]:
                        serial += 1
                    used[candidate["exam_school_id"]].add(serial)
                school_id = candidate["school_student_id"] or _format_id(prefix, separator, padding, serial)
                connection.execute(
                    text(
                        "UPDATE ssn_exam_candidates "
                        "SET school_student_serial = :serial, school_student_id = :school_id "
                        "WHERE id = :id"
                    ),
                    {"serial": serial, "school_id": school_id, "id": candidate["id"]},
                )

            connection.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_ssn_exam_school_student_serial_idx "
                "ON ssn_exam_candidates (exam_school_id, school_student_serial)"
            ))
            connection.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_ssn_exam_school_student_id_idx "
                "ON ssn_exam_candidates (exam_school_id, school_student_id)"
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
