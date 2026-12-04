"""Create the portal-agnostic notification and Web Push tables."""

import argparse
import os
import sys

from sqlalchemy import text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.central_notifications import (
    NotificationPushOutbox,
    NotificationSubscription,
    PortalNotification,
    PortalNotificationReceipt,
    PortalNotificationTarget,
    upsert_teacher_announcement_notification,
)
from app.models import School, User
from app.teacher_notifications import TeacherAnnouncement, TeacherAnnouncementTarget


VERSION = "phase_49_central_notifications_v1"


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text(
                    "SELECT pg_advisory_xact_lock(hashtext(:lock_name)::bigint)"
                ), {"lock_name": VERSION})
            db.metadata.create_all(bind=connection, tables=[
                # Include the existing principal tables so SQLAlchemy can
                # resolve notification foreign keys even when this migration
                # runs before the full model graph has been traversed.
                School.__table__,
                User.__table__,
                NotificationSubscription.__table__,
                PortalNotification.__table__,
                PortalNotificationTarget.__table__,
                PortalNotificationReceipt.__table__,
                NotificationPushOutbox.__table__,
            ])
            dialect = connection.dialect.name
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
                    "VALUES (:version, CURRENT_TIMESTAMP) ON CONFLICT (version) DO NOTHING"
                )
            connection.execute(text(statement), {"version": VERSION})
        # Preserve existing teacher announcements after the DDL transaction is
        # closed. This keeps SQLite and PostgreSQL session transactions clean.
        for announcement in TeacherAnnouncement.query.all():
            teacher_ids = [row.teacher_id for row in TeacherAnnouncementTarget.query.filter_by(
                announcement_id=announcement.id,
            ).all()]
            upsert_teacher_announcement_notification(announcement, teacher_ids)
        db.session.commit()
        return {"status": "applied", "version": VERSION}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']} ({result['status']})")


if __name__ == "__main__":
    main()
