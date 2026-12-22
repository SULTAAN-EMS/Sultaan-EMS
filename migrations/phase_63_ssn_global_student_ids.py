"""Add immutable, organization-wide SSN student IDs."""

import os
import re
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_63_ssn_global_student_ids_v1"


def _clean(value, fallback):
    cleaned = re.sub(r"[^A-Z0-9]", "", str(value or "").upper())
    return cleaned or fallback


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

            organization_columns = {
                column["name"] for column in inspect(connection).get_columns("ssn_organizations")
            }
            if "candidate_id_constant" not in organization_columns:
                connection.execute(text(
                    "ALTER TABLE ssn_organizations "
                    "ADD COLUMN candidate_id_constant VARCHAR(30) NOT NULL DEFAULT 'SSN'"
                ))
            if "candidate_id_separator" not in organization_columns:
                connection.execute(text(
                    "ALTER TABLE ssn_organizations "
                    "ADD COLUMN candidate_id_separator VARCHAR(3) NOT NULL DEFAULT '-'"
                ))
            if "candidate_id_padding" not in organization_columns:
                connection.execute(text(
                    "ALTER TABLE ssn_organizations "
                    "ADD COLUMN candidate_id_padding INTEGER NOT NULL DEFAULT 4"
                ))
            if "next_candidate_serial" not in organization_columns:
                connection.execute(text(
                    "ALTER TABLE ssn_organizations "
                    "ADD COLUMN next_candidate_serial INTEGER NOT NULL DEFAULT 1"
                ))

            candidate_columns = {
                column["name"] for column in inspect(connection).get_columns("ssn_exam_candidates")
            }
            if "global_student_serial" not in candidate_columns:
                connection.execute(text(
                    "ALTER TABLE ssn_exam_candidates ADD COLUMN global_student_serial INTEGER"
                ))

            organizations = connection.execute(text(
                "SELECT id, code, candidate_id_constant, candidate_id_separator, "
                "candidate_id_padding, next_candidate_serial "
                "FROM ssn_organizations"
            )).mappings().all()
            organization_config = {}
            for organization in organizations:
                constant = _clean(organization["candidate_id_constant"], _clean(organization["code"], "SSN"))
                separator = organization["candidate_id_separator"] if organization["candidate_id_separator"] in {"", "-", "/"} else "-"
                try:
                    padding = min(max(int(organization["candidate_id_padding"] or 4), 1), 8)
                except (TypeError, ValueError):
                    padding = 4
                organization_config[organization["id"]] = {
                    "constant": constant,
                    "separator": separator,
                    "padding": padding,
                    "next": max(int(organization["next_candidate_serial"] or 1), 1),
                }
                connection.execute(
                    text(
                        "UPDATE ssn_organizations SET candidate_id_constant = :constant, "
                        "candidate_id_separator = :separator, candidate_id_padding = :padding "
                        "WHERE id = :id"
                    ),
                    {"constant": constant, "separator": separator, "padding": padding, "id": organization["id"]},
                )

            # Only IDs already using the new three-part format are backfilled.
            # Legacy school IDs remain exactly as issued.
            candidates = connection.execute(text(
                "SELECT c.id, c.school_student_id, c.global_student_serial, "
                "o.id AS organization_id, o.candidate_id_constant, o.candidate_id_separator, "
                "s.student_id_prefix, s.code AS school_code "
                "FROM ssn_exam_candidates c "
                "JOIN ssn_joint_exams e ON e.id = c.exam_id "
                "JOIN ssn_organizations o ON o.id = e.organization_id "
                "JOIN ssn_schools s ON s.id = c.school_id "
                "ORDER BY c.id"
            )).mappings().all()
            used_serials = set()
            max_serial_by_org = {}
            for candidate in candidates:
                if candidate["global_student_serial"] is not None:
                    serial = int(candidate["global_student_serial"])
                    used_serials.add(serial)
                    organization_id = candidate["organization_id"]
                    max_serial_by_org[organization_id] = max(max_serial_by_org.get(organization_id, 0), serial)
                    continue
                constant = _clean(candidate["candidate_id_constant"], "SSN")
                separator = candidate["candidate_id_separator"] if candidate["candidate_id_separator"] in {"", "-", "/"} else "-"
                school_prefix = _clean(candidate["student_id_prefix"], _clean(candidate["school_code"], "SCH"))
                pattern = rf"^{re.escape(constant)}{re.escape(separator)}{re.escape(school_prefix)}{re.escape(separator)}(\d+)$"
                match = re.fullmatch(pattern, str(candidate["school_student_id"] or ""))
                if not match:
                    continue
                serial = int(match.group(1))
                if serial in used_serials:
                    continue
                used_serials.add(serial)
                organization_id = candidate["organization_id"]
                max_serial_by_org[organization_id] = max(max_serial_by_org.get(organization_id, 0), serial)
                connection.execute(
                    text(
                        "UPDATE ssn_exam_candidates SET global_student_serial = :serial WHERE id = :id"
                    ),
                    {"serial": serial, "id": candidate["id"]},
                )

            for organization_id, config in organization_config.items():
                next_serial = max(config["next"], max_serial_by_org.get(organization_id, 0) + 1)
                connection.execute(
                    text(
                        "UPDATE ssn_organizations SET next_candidate_serial = :next_serial WHERE id = :id"
                    ),
                    {"next_serial": next_serial, "id": organization_id},
                )

            connection.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_ssn_exam_candidates_global_serial_idx "
                "ON ssn_exam_candidates (global_student_serial)"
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
