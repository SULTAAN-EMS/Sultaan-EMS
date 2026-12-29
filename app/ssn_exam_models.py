"""Isolated data model for the SSN joint examination workflow.

The SSN examination is deliberately separate from the school's existing
Student, Exam, Result, Hall and SeatMixer records.  A candidate can keep a
provenance link to a source student, but every value used by the joint exam is
stored as a snapshot so later school changes cannot rewrite an exam record.
"""

from datetime import datetime

from werkzeug.security import check_password_hash, generate_password_hash

from . import db


class SsnOrganization(db.Model):
    __tablename__ = "ssn_organizations"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(40), nullable=False, unique=True, index=True)
    name = db.Column(db.String(180), nullable=False)
    logo_path = db.Column(db.String(500), nullable=True)
    # The organization controls the stable, human-readable SSN student ID
    # format. The counter remains a fallback; released IDs are handled by the
    # school-scoped reuse ledger below.
    candidate_id_constant = db.Column(db.String(30), nullable=False, default="SSN")
    candidate_id_separator = db.Column(db.String(3), nullable=False, default="-")
    candidate_id_padding = db.Column(db.Integer, nullable=False, default=4)
    # Sticker/reference codes are separate from the immutable student ID.
    reference_code_constant = db.Column(db.String(30), nullable=False, default="SSN")
    reference_code_separator = db.Column(db.String(3), nullable=False, default="-")
    reference_code_mode = db.Column(db.String(20), nullable=False, default="alphanumeric")
    reference_code_length = db.Column(db.Integer, nullable=False, default=4)
    next_candidate_serial = db.Column(db.Integer, nullable=False, default=1)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    schools = db.relationship("SsnSchool", back_populates="organization", cascade="all, delete-orphan")
    exams = db.relationship("SsnJointExam", back_populates="organization", cascade="all, delete-orphan")


class SsnSchool(db.Model):
    __tablename__ = "ssn_schools"

    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey("ssn_organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    code = db.Column(db.String(50), nullable=False)
    name = db.Column(db.String(180), nullable=False)
    logo_path = db.Column(db.String(500), nullable=True)
    student_id_prefix = db.Column(db.String(30), nullable=False, default="")
    student_id_separator = db.Column(db.String(3), nullable=False, default="-")
    student_id_padding = db.Column(db.Integer, nullable=False, default=3)
    contact_name = db.Column(db.String(150), nullable=True)
    contact_phone = db.Column(db.String(50), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    organization = db.relationship("SsnOrganization", back_populates="schools")
    exam_memberships = db.relationship("SsnExamSchool", back_populates="school", cascade="all, delete-orphan")

    __table_args__ = (db.UniqueConstraint("organization_id", "code", name="uq_ssn_school_org_code"),)


class SsnJointExam(db.Model):
    __tablename__ = "ssn_joint_exams"

    STATUS_VALUES = ("draft", "registration", "locked", "marking", "approved", "published", "archived")

    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey("ssn_organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    exam_code = db.Column(db.String(60), nullable=False, unique=True, index=True)
    title = db.Column(db.String(220), nullable=False)
    logo_path = db.Column(db.String(500), nullable=True)
    academic_year_label = db.Column(db.String(60), nullable=True)
    official_date = db.Column(db.Date, nullable=True)
    level_scope = db.Column(db.String(120), nullable=False, default="Form 4 · Grade 8")
    status = db.Column(db.String(30), nullable=False, default="draft", index=True)
    notes = db.Column(db.Text, nullable=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    organization = db.relationship("SsnOrganization", back_populates="exams")
    school_memberships = db.relationship("SsnExamSchool", back_populates="exam", cascade="all, delete-orphan")
    candidates = db.relationship("SsnExamCandidate", back_populates="exam", cascade="all, delete-orphan")
    subjects = db.relationship("SsnExamSubject", back_populates="exam", cascade="all, delete-orphan", order_by="SsnExamSubject.sort_order")
    halls = db.relationship("SsnExamHall", back_populates="exam", cascade="all, delete-orphan")


class SsnExamSchool(db.Model):
    __tablename__ = "ssn_exam_schools"

    id = db.Column(db.Integer, primary_key=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("ssn_joint_exams.id", ondelete="CASCADE"), nullable=False, index=True)
    school_id = db.Column(db.Integer, db.ForeignKey("ssn_schools.id", ondelete="CASCADE"), nullable=False, index=True)
    coordinator_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    submission_enabled = db.Column(db.Boolean, nullable=False, default=False)
    joined_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    exam = db.relationship("SsnJointExam", back_populates="school_memberships")
    school = db.relationship("SsnSchool", back_populates="exam_memberships")
    candidates = db.relationship("SsnExamCandidate", back_populates="exam_school", cascade="all, delete-orphan")
    submission_account = db.relationship(
        "SsnSchoolAccount",
        back_populates="exam_school",
        uselist=False,
        cascade="all, delete-orphan",
    )

    __table_args__ = (db.UniqueConstraint("exam_id", "school_id", name="uq_ssn_exam_school"),)


class SsnSchoolAccount(db.Model):
    """Submission-only credential scoped to one school membership and exam."""

    __tablename__ = "ssn_school_accounts"

    id = db.Column(db.Integer, primary_key=True)
    exam_school_id = db.Column(db.Integer, db.ForeignKey("ssn_exam_schools.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    username = db.Column(db.String(100), nullable=False, unique=True, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    last_login_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    exam_school = db.relationship("SsnExamSchool", back_populates="submission_account")

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class SsnCandidateImportBatch(db.Model):
    __tablename__ = "ssn_candidate_import_batches"

    id = db.Column(db.Integer, primary_key=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("ssn_joint_exams.id", ondelete="CASCADE"), nullable=False, index=True)
    school_id = db.Column(db.Integer, db.ForeignKey("ssn_schools.id", ondelete="CASCADE"), nullable=False, index=True)
    source_type = db.Column(db.String(30), nullable=False, default="manual")
    original_filename = db.Column(db.String(255), nullable=True)
    content_hash = db.Column(db.String(64), nullable=True, index=True)
    row_count = db.Column(db.Integer, nullable=False, default=0)
    status = db.Column(db.String(30), nullable=False, default="created")
    imported_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class SsnExamCandidate(db.Model):
    __tablename__ = "ssn_exam_candidates"

    id = db.Column(db.Integer, primary_key=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("ssn_joint_exams.id", ondelete="CASCADE"), nullable=False, index=True)
    exam_school_id = db.Column(db.Integer, db.ForeignKey("ssn_exam_schools.id", ondelete="CASCADE"), nullable=False, index=True)
    school_id = db.Column(db.Integer, db.ForeignKey("ssn_schools.id", ondelete="CASCADE"), nullable=False, index=True)
    source_student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="SET NULL"), nullable=True, index=True)
    import_batch_id = db.Column(db.Integer, db.ForeignKey("ssn_candidate_import_batches.id", ondelete="SET NULL"), nullable=True)
    source_type = db.Column(db.String(30), nullable=False, default="external")
    source_student_code = db.Column(db.String(80), nullable=True)
    external_reference = db.Column(db.String(100), nullable=True)
    candidate_code = db.Column(db.String(80), nullable=False, unique=True, index=True)
    school_student_id = db.Column(db.String(80), nullable=True, index=True)
    school_student_serial = db.Column(db.Integer, nullable=True, index=True)
    # New SSN IDs use this globally unique serial. Deleted rows release these
    # numeric fields while retaining an EX-prefixed historical ID.
    global_student_serial = db.Column(db.Integer, nullable=True, unique=True, index=True)
    qr_token = db.Column(db.String(160), nullable=False, unique=True, index=True)
    full_name_snapshot = db.Column(db.String(220), nullable=False)
    mother_name_snapshot = db.Column(db.String(220), nullable=True)
    phone_snapshot = db.Column(db.String(50), nullable=True)
    gender_snapshot = db.Column(db.String(30), nullable=True)
    level_label = db.Column(db.String(100), nullable=False)
    class_label = db.Column(db.String(100), nullable=False)
    section_label = db.Column(db.String(100), nullable=True)
    photo_path_snapshot = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(30), nullable=False, default="active", index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    exam = db.relationship("SsnJointExam", back_populates="candidates")
    exam_school = db.relationship("SsnExamSchool", back_populates="candidates")
    source_student = db.relationship("Student", foreign_keys=[source_student_id])
    papers = db.relationship("SsnCandidatePaper", back_populates="candidate", cascade="all, delete-orphan")
    results = db.relationship("SsnCandidateResult", back_populates="candidate", cascade="all, delete-orphan")
    admission_card = db.relationship("SsnAdmissionCard", back_populates="candidate", uselist=False, cascade="all, delete-orphan")
    change_requests = db.relationship(
        "SsnCandidateChangeRequest",
        back_populates="candidate",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        db.UniqueConstraint("exam_id", "source_student_id", name="uq_ssn_exam_source_student"),
        db.UniqueConstraint("exam_id", "external_reference", name="uq_ssn_exam_external_reference"),
        db.UniqueConstraint("exam_school_id", "school_student_serial", name="uq_ssn_exam_school_student_serial"),
        db.UniqueConstraint("exam_school_id", "school_student_id", name="uq_ssn_exam_school_student_id"),
        db.Index("idx_ssn_candidate_school_status_name", "exam_school_id", "status", "full_name_snapshot"),
        db.Index("idx_ssn_candidate_exam_status", "exam_id", "status"),
    )


class SsnStudentIdHistory(db.Model):
    """Release/reuse ledger for SSN student IDs.

    Sticker/reference codes remain permanently reserved, but a deleted
    student's human-readable SSN ID can be reused after its old snapshot is
    marked with the ``EX-`` prefix. This ledger also preserves the released ID
    when the SSN snapshot is permanently removed.
    """

    __tablename__ = "ssn_student_id_history"

    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_organizations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_schools.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    exam_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_joint_exams.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    candidate_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_exam_candidates.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    student_id = db.Column(db.String(80), nullable=False)
    released_id = db.Column(db.String(100), nullable=False)
    serial = db.Column(db.Integer, nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default="released", index=True)
    released_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    reused_at = db.Column(db.DateTime, nullable=True)
    reused_by_candidate_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_exam_candidates.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    organization = db.relationship("SsnOrganization")
    school = db.relationship("SsnSchool")
    exam = db.relationship("SsnJointExam")
    candidate = db.relationship(
        "SsnExamCandidate",
        foreign_keys=[candidate_id],
    )
    reused_by_candidate = db.relationship(
        "SsnExamCandidate",
        foreign_keys=[reused_by_candidate_id],
    )

    __table_args__ = (
        db.Index(
            "idx_ssn_student_id_history_reusable",
            "organization_id",
            "school_id",
            "status",
            "reused_at",
        ),
    )


class SsnCandidateChangeRequest(db.Model):
    """Audited school request to change an SSN candidate snapshot.

    The request stores both sides of the change. Approval updates the single
    SSN snapshot that every SSN module reads; rejection leaves it untouched.
    """

    __tablename__ = "ssn_candidate_change_requests"

    id = db.Column(db.Integer, primary_key=True)
    exam_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_joint_exams.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    candidate_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_exam_candidates.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    requested_by_account_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_school_accounts.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    before_json = db.Column(db.Text, nullable=False)
    proposed_json = db.Column(db.Text, nullable=False)
    reason = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(30), nullable=False, default="pending", index=True)
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    decided_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    candidate = db.relationship("SsnExamCandidate", back_populates="change_requests")
    requested_by_account = db.relationship("SsnSchoolAccount")
    decided_by = db.relationship("User")

    __table_args__ = (
        db.Index("idx_ssn_change_request_exam_status_created", "exam_id", "status", "created_at", "id"),
    )


class SsnCandidateReferenceCode(db.Model):
    """Permanent reservation ledger for SSN sticker/reference codes.

    Rows are intentionally not cascaded from candidates or exams. A code that
    was once issued must never be silently reused after an edit or deletion.
    """

    __tablename__ = "ssn_candidate_reference_codes"

    id = db.Column(db.Integer, primary_key=True)
    reference_code = db.Column(db.String(80), nullable=False, unique=True, index=True)
    candidate_id = db.Column(db.Integer, nullable=True, index=True)
    exam_id = db.Column(db.Integer, nullable=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class SsnExamSubject(db.Model):
    __tablename__ = "ssn_exam_subjects"

    id = db.Column(db.Integer, primary_key=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("ssn_joint_exams.id", ondelete="CASCADE"), nullable=False, index=True)
    name = db.Column(db.String(160), nullable=False)
    max_score = db.Column(db.Numeric(7, 2), nullable=False, default=100)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    exam = db.relationship("SsnJointExam", back_populates="subjects")
    papers = db.relationship("SsnCandidatePaper", back_populates="subject", cascade="all, delete-orphan")
    results = db.relationship("SsnCandidateResult", back_populates="subject", cascade="all, delete-orphan")

    __table_args__ = (db.UniqueConstraint("exam_id", "name", name="uq_ssn_exam_subject"),)


class SsnExamSubjectCoreMap(db.Model):
    """Read-only bridge from an SSN subject to the core Setup offering.

    One SSN subject may be offered at both SSN levels, so the bridge points to
    the year-scoped offering rather than forcing a single legacy subject row.
    """

    __tablename__ = "ssn_exam_subject_core_maps"

    id = db.Column(db.Integer, primary_key=True)
    ssn_subject_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_exam_subjects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    core_year_subject_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_subjects.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    core_subject_id = db.Column(
        db.Integer,
        db.ForeignKey("subjects.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    ssn_subject = db.relationship("SsnExamSubject", backref=db.backref("core_maps", cascade="all, delete-orphan"))
    core_year_subject = db.relationship("AcademicYearSubject")
    core_subject = db.relationship("Subject")

    __table_args__ = (
        db.UniqueConstraint(
            "ssn_subject_id",
            "core_year_subject_id",
            name="uq_ssn_subject_core_year_subject",
        ),
    )


class SsnTeacherAssignment(db.Model):
    """SSN-only result-entry assignment.

    A teacher may have several rows for one SSN exam and several teachers may
    share the same subject.  ``ssn_subject_id is NULL`` is retained as the
    backwards-compatible "all SSN subjects" assignment.
    """

    __tablename__ = "ssn_teacher_assignments"

    id = db.Column(db.Integer, primary_key=True)
    exam_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_joint_exams.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    exam_school_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_exam_schools.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    teacher_id = db.Column(
        db.Integer,
        db.ForeignKey("teachers.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    ssn_subject_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_exam_subjects.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    academic_year_class_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_classes.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    # Stable, non-null for every newly-created row.  It lets PostgreSQL and
    # SQLite enforce the assignment scope without NULL uniqueness surprises.
    assignment_key = db.Column(db.String(255), nullable=True, unique=True, index=True)

    exam = db.relationship("SsnJointExam")
    exam_school = db.relationship("SsnExamSchool")
    teacher = db.relationship("Teacher")
    ssn_subject = db.relationship("SsnExamSubject")
    academic_year_level = db.relationship("AcademicYearLevel")
    academic_year_class = db.relationship("AcademicYearClass")
    created_by = db.relationship("User")

    __table_args__ = (
        db.UniqueConstraint(
            "exam_id",
            "teacher_id",
            "ssn_subject_id",
            "exam_school_id",
            "academic_year_level_id",
            "academic_year_class_id",
            name="uq_ssn_teacher_assignment_scope",
        ),
    )

    @staticmethod
    def make_assignment_key(
        exam_id,
        teacher_id,
        ssn_subject_id=None,
        exam_school_id=None,
        academic_year_level_id=None,
        academic_year_class_id=None,
    ):
        """Return the canonical key for one SSN teacher/scope assignment."""
        values = (
            exam_id,
            teacher_id,
            ssn_subject_id,
            exam_school_id,
            academic_year_level_id,
            academic_year_class_id,
        )
        return "|".join(str(value if value is not None else 0) for value in values)


class SsnCandidatePaper(db.Model):
    __tablename__ = "ssn_candidate_papers"

    id = db.Column(db.Integer, primary_key=True)
    candidate_id = db.Column(db.Integer, db.ForeignKey("ssn_exam_candidates.id", ondelete="CASCADE"), nullable=False, index=True)
    subject_id = db.Column(db.Integer, db.ForeignKey("ssn_exam_subjects.id", ondelete="CASCADE"), nullable=False, index=True)
    blind_code = db.Column(db.String(100), nullable=False, unique=True, index=True)
    qr_token = db.Column(db.String(160), nullable=False, unique=True, index=True)
    status = db.Column(db.String(30), nullable=False, default="issued", index=True)
    issued_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    candidate = db.relationship("SsnExamCandidate", back_populates="papers")
    subject = db.relationship("SsnExamSubject", back_populates="papers")

    __table_args__ = (db.UniqueConstraint("candidate_id", "subject_id", name="uq_ssn_candidate_subject_paper"),)


class SsnExamHall(db.Model):
    __tablename__ = "ssn_exam_halls"

    id = db.Column(db.Integer, primary_key=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("ssn_joint_exams.id", ondelete="CASCADE"), nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    level_label = db.Column(db.String(100), nullable=True)
    capacity = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    exam = db.relationship("SsnJointExam", back_populates="halls")
    seats = db.relationship("SsnSeatAssignment", back_populates="hall", cascade="all, delete-orphan")

    __table_args__ = (db.UniqueConstraint("exam_id", "name", name="uq_ssn_exam_hall"),)


class SsnSeatAssignment(db.Model):
    __tablename__ = "ssn_seat_assignments"

    id = db.Column(db.Integer, primary_key=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("ssn_joint_exams.id", ondelete="CASCADE"), nullable=False, index=True)
    hall_id = db.Column(db.Integer, db.ForeignKey("ssn_exam_halls.id", ondelete="CASCADE"), nullable=False, index=True)
    candidate_id = db.Column(db.Integer, db.ForeignKey("ssn_exam_candidates.id", ondelete="CASCADE"), nullable=False, index=True)
    seat_number = db.Column(db.String(40), nullable=False)
    version = db.Column(db.Integer, nullable=False, default=1)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    hall = db.relationship("SsnExamHall", back_populates="seats")
    candidate = db.relationship("SsnExamCandidate")

    __table_args__ = (
        db.UniqueConstraint("exam_id", "candidate_id", name="uq_ssn_exam_candidate_seat"),
        db.UniqueConstraint("hall_id", "seat_number", name="uq_ssn_hall_seat"),
    )


class SsnCandidateResult(db.Model):
    __tablename__ = "ssn_candidate_results"

    id = db.Column(db.Integer, primary_key=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("ssn_joint_exams.id", ondelete="CASCADE"), nullable=False, index=True)
    candidate_id = db.Column(db.Integer, db.ForeignKey("ssn_exam_candidates.id", ondelete="CASCADE"), nullable=False, index=True)
    subject_id = db.Column(db.Integer, db.ForeignKey("ssn_exam_subjects.id", ondelete="CASCADE"), nullable=False, index=True)
    points = db.Column(db.Numeric(7, 2), nullable=True)
    max_score = db.Column(db.Numeric(7, 2), nullable=False, default=100)
    status = db.Column(db.String(30), nullable=False, default="draft", index=True)
    # Each candidate/subject may be submitted at most five times by the
    # teacher. The current row is the latest version; older versions live in
    # SsnResultChangeRequest for audit/review.
    submission_count = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    entered_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    submitted_at = db.Column(db.DateTime, nullable=True)
    approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    published_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    candidate = db.relationship("SsnExamCandidate", back_populates="results")
    subject = db.relationship("SsnExamSubject", back_populates="results")
    change_requests = db.relationship("SsnResultChangeRequest", back_populates="result", cascade="all, delete-orphan")

    __table_args__ = (
        db.UniqueConstraint("candidate_id", "subject_id", name="uq_ssn_candidate_subject_result"),
        db.Index("idx_ssn_result_exam_status_updated", "exam_id", "status", "updated_at", "id"),
        db.Index("idx_ssn_result_candidate_status", "candidate_id", "status"),
    )


class SsnResultChangeRequest(db.Model):
    __tablename__ = "ssn_result_change_requests"

    id = db.Column(db.Integer, primary_key=True)
    result_id = db.Column(db.Integer, db.ForeignKey("ssn_candidate_results.id", ondelete="CASCADE"), nullable=False, index=True)
    old_points = db.Column(db.Numeric(7, 2), nullable=True)
    new_points = db.Column(db.Numeric(7, 2), nullable=True)
    reason = db.Column(db.Text, nullable=False)
    evidence_path = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(30), nullable=False, default="pending", index=True)
    requested_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    decided_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    result = db.relationship("SsnCandidateResult", back_populates="change_requests")


class SsnAuditEvent(db.Model):
    __tablename__ = "ssn_audit_events"

    id = db.Column(db.Integer, primary_key=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("ssn_joint_exams.id", ondelete="SET NULL"), nullable=True, index=True)
    school_id = db.Column(db.Integer, db.ForeignKey("ssn_schools.id", ondelete="SET NULL"), nullable=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    event_type = db.Column(db.String(60), nullable=False, index=True)
    module = db.Column(db.String(120), nullable=True)
    action = db.Column(db.String(120), nullable=True)
    details_json = db.Column(db.Text, nullable=True)
    ip_address = db.Column(db.String(64), nullable=True)
    user_agent = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    __table_args__ = (
        db.Index("idx_ssn_audit_exam_created", "exam_id", "created_at", "id"),
    )


class SsnAdmissionCard(db.Model):
    """Official SSN admission-card issue for one frozen candidate snapshot."""

    __tablename__ = "ssn_admission_cards"

    STATUS_VALUES = ("issued", "printed", "revoked")

    id = db.Column(db.Integer, primary_key=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("ssn_joint_exams.id", ondelete="CASCADE"), nullable=False, index=True)
    candidate_id = db.Column(db.Integer, db.ForeignKey("ssn_exam_candidates.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    school_id = db.Column(db.Integer, db.ForeignKey("ssn_schools.id", ondelete="CASCADE"), nullable=False, index=True)
    card_number = db.Column(db.String(100), nullable=False, unique=True, index=True)
    status = db.Column(db.String(30), nullable=False, default="issued", index=True)
    issued_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    printed_at = db.Column(db.DateTime, nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    exam = db.relationship("SsnJointExam")
    candidate = db.relationship("SsnExamCandidate", back_populates="admission_card")
    school = db.relationship("SsnSchool")


class SsnCoreIntegration(db.Model):
    """Explicit bridge from one isolated SSN exam to the existing EMS exam."""

    __tablename__ = "ssn_core_integrations"

    id = db.Column(db.Integer, primary_key=True)
    ssn_exam_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_joint_exams.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    core_exam_id = db.Column(
        db.Integer,
        db.ForeignKey("exams.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
        index=True,
    )
    status = db.Column(db.String(20), nullable=False, default="linked", index=True)
    linked_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    linked_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    ssn_exam = db.relationship("SsnJointExam", backref=db.backref("core_integration", uselist=False))
    core_exam = db.relationship("Exam", foreign_keys=[core_exam_id])


class SsnCandidateCoreMap(db.Model):
    """Candidate-to-Student map used by the existing EMS modules."""

    __tablename__ = "ssn_candidate_core_maps"

    id = db.Column(db.Integer, primary_key=True)
    ssn_exam_id = db.Column(db.Integer, db.ForeignKey("ssn_joint_exams.id", ondelete="CASCADE"), nullable=False, index=True)
    candidate_id = db.Column(
        db.Integer,
        db.ForeignKey("ssn_exam_candidates.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    core_student_id = db.Column(
        db.Integer,
        db.ForeignKey("students.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    mapping_source = db.Column(db.String(30), nullable=False, default="copied_source")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    ssn_exam = db.relationship("SsnJointExam")
    candidate = db.relationship("SsnExamCandidate")
    core_student = db.relationship("Student", foreign_keys=[core_student_id])

    __table_args__ = (
        db.UniqueConstraint("ssn_exam_id", "core_student_id", name="uq_ssn_exam_core_student"),
    )
