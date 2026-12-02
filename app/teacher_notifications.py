"""Database models for administrator announcements shown in the teacher portal."""

from datetime import datetime

from . import db


class TeacherAnnouncement(db.Model):
    __tablename__ = "teacher_announcements"

    id = db.Column(db.Integer, primary_key=True)
    # Keep this optional for the current single-school deployment.  A future
    # tenant migration can populate it without making the announcement feature
    # depend on tenant-only models during application startup.
    school_id = db.Column(db.Integer, nullable=True, index=True)
    created_by_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    title = db.Column(db.String(180), nullable=False)
    message = db.Column(db.Text, nullable=False)
    audience = db.Column(db.String(16), nullable=False, default="all", index=True)
    show_popup = db.Column(db.Boolean, nullable=False, default=True)
    send_device = db.Column(db.Boolean, nullable=False, default=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    starts_at = db.Column(db.DateTime, nullable=True, index=True)
    expires_at = db.Column(db.DateTime, nullable=True, index=True)
    published_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.CheckConstraint("audience IN ('all', 'selected')", name="ck_teacher_announcement_audience"),
    )


class TeacherAnnouncementTarget(db.Model):
    __tablename__ = "teacher_announcement_targets"

    id = db.Column(db.Integer, primary_key=True)
    announcement_id = db.Column(
        db.Integer,
        db.ForeignKey("teacher_announcements.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    teacher_id = db.Column(
        db.Integer,
        db.ForeignKey("teachers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    __table_args__ = (
        db.UniqueConstraint(
            "announcement_id",
            "teacher_id",
            name="uq_teacher_announcement_target",
        ),
    )


class TeacherAnnouncementRead(db.Model):
    __tablename__ = "teacher_announcement_reads"

    id = db.Column(db.Integer, primary_key=True)
    announcement_id = db.Column(
        db.Integer,
        db.ForeignKey("teacher_announcements.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    teacher_id = db.Column(
        db.Integer,
        db.ForeignKey("teachers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    read_at = db.Column(db.DateTime, nullable=True)
    dismissed_at = db.Column(db.DateTime, nullable=True)
    device_notified_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        db.UniqueConstraint(
            "announcement_id",
            "teacher_id",
            name="uq_teacher_announcement_read",
        ),
    )
