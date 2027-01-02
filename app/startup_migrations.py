"""Apply migrations required by the teacher result workflow before serving."""


def apply_teacher_result_report_migrations(database_url):
    url = str(database_url or "").strip().lower()
    # The SSN identity ledger is also needed by local development. Without
    # this additive migration, candidates deleted before phase 74 keep their
    # old live-looking ID and the next-ID preview cannot reuse it.
    from migrations.phase_74_ssn_reusable_deleted_ids import upgrade as release_deleted_ssn_ids
    if not url.startswith(("postgres://", "postgresql://", "postgresql+")):
        return release_deleted_ssn_ids()

    from migrations.phase_27_teacher_missing_mark_reports import upgrade as create_reports
    from migrations.phase_28_teacher_missing_mark_unreadable_reason import upgrade as extend_reasons
    from migrations.phase_47_teacher_announcements import upgrade as create_teacher_announcements
    from migrations.phase_48_teacher_announcement_tracking import upgrade as create_teacher_announcement_tracking
    from migrations.phase_49_central_notifications import upgrade as create_central_notifications
    from migrations.phase_51_teacher_full_audit import upgrade as create_teacher_full_audit
    from migrations.phase_52_teacher_audit_gps import upgrade as add_teacher_audit_gps
    from migrations.phase_53_staff_id_cards import upgrade as create_staff_id_cards
    from migrations.phase_54_student_portal_audit import upgrade as create_student_portal_audit
    from migrations.phase_55_student_results_visibility import upgrade as create_student_results_visibility
    from migrations.phase_56_ssn_joint_exam_foundation import upgrade as create_ssn_joint_exam_foundation
    from migrations.phase_57_ssn_admission_cards import upgrade as create_ssn_admission_cards
    from migrations.phase_58_ssn_core_integration import upgrade as create_ssn_core_integration
    from migrations.phase_59_ssn_exam_logo import upgrade as add_ssn_exam_logo
    from migrations.phase_60_ssn_organization_logo import upgrade as add_ssn_organization_logo
    from migrations.phase_61_ssn_school_student_ids import upgrade as add_ssn_school_student_ids
    from migrations.phase_62_ssn_candidate_phone import upgrade as add_ssn_candidate_phone
    from migrations.phase_63_ssn_global_student_ids import upgrade as add_ssn_global_student_ids
    from migrations.phase_64_ssn_teacher_subject_bridges import upgrade as add_ssn_teacher_subject_bridges
    from migrations.phase_65_ssn_exam_teacher_scope import upgrade as add_ssn_exam_teacher_scope
    from migrations.phase_72_ssn_multi_teacher_subject_assignments import upgrade as add_ssn_multi_teacher_subject_assignments
    from migrations.phase_78_school_exam_scope_restrictions import upgrade as add_school_exam_scope_restrictions
    from migrations.phase_79_remove_core_exam_demo_classes import upgrade as remove_core_exam_demo_classes
    from migrations.phase_80_remove_year_exam_demo_classes import upgrade as remove_year_exam_demo_classes
    from migrations.phase_81_school_exam_paper_storage import upgrade as add_school_exam_paper_storage
    from migrations.phase_84_student_portal_accounts import upgrade as add_student_portal_accounts
    from migrations.phase_85_student_portal_visitor_scope import upgrade as add_student_portal_visitor_scope
    from migrations.phase_86_student_portal_account_photo import upgrade as add_student_portal_account_photo
    from migrations.phase_87_student_portal_password_history import upgrade as add_student_portal_password_history
    create_reports()
    extend_reasons()
    # The Render service starts through ``run:app``. Keep the announcement
    # schema in that startup path so a service whose Start Command bypasses
    # the Procfile migration chain can still self-heal before serving requests.
    create_teacher_announcements()
    create_teacher_announcement_tracking()
    create_central_notifications()
    create_teacher_full_audit()
    add_teacher_audit_gps()
    create_staff_id_cards()
    create_student_portal_audit()
    create_student_results_visibility()
    create_ssn_joint_exam_foundation()
    create_ssn_admission_cards()
    create_ssn_core_integration()
    add_ssn_exam_logo()
    add_ssn_organization_logo()
    add_ssn_school_student_ids()
    add_ssn_candidate_phone()
    add_ssn_global_student_ids()
    add_ssn_teacher_subject_bridges()
    # Normalize the old exam-wide bridge before replacing its one-row-per-
    # teacher constraint with the multi-subject scope key.
    add_ssn_exam_teacher_scope()
    add_ssn_multi_teacher_subject_assignments()
    add_school_exam_scope_restrictions()
    remove_core_exam_demo_classes()
    remove_year_exam_demo_classes()
    add_school_exam_paper_storage()
    add_student_portal_accounts()
    add_student_portal_visitor_scope()
    add_student_portal_account_photo()
    add_student_portal_password_history()
    release_deleted_ssn_ids()
    return True
