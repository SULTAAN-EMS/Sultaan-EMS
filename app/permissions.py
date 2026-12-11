from functools import wraps

from flask import abort, request
from flask_login import current_user

from .tenant_context import school_membership_for_user


PERMISSIONS = [
    ("dashboard", "Dashboard"),
    ("students", "Students"),
    ("results", "Results"),
    ("subjects", "Subjects"),
    ("classes", "Classes"),
    ("exams", "Exams"),
    ("academic_years", "Academic Years"),
    ("users", "Users"),
    ("settings", "Settings"),
    ("import", "Import"),
    ("export", "Export"),
    ("reports", "Reports"),
    ("print", "Print"),
    ("publish_results", "Publish Results"),
    ("lock_results", "Lock Results"),
    ("unlock_results", "Unlock Results"),
    ("attendance", "Attendance"),
    ("id_cards", "ID Cards"),
    ("advanced_results", "Advanced Results"),
    ("teachers", "Teacher Department"),
    ("qr_verification", "QR Verification"),
    ("system_settings", "System Settings"),
    ("backup", "Backup"),
    ("restore", "Restore"),
    ("manage_academic_structure", "System Setup"),
    ("seat_arrangement", "Seat Arrangement"),
    ("finance.view", "Finance View"),
    ("finance.manage", "Finance Manage"),
    ("finance.post", "Finance Post"),
    ("finance.approve", "Finance Approve"),
    ("finance.audit", "Finance Audit"),
    ("finance.close_period", "Finance Close Period"),
    ("behavior.view", "Behavior View"),
    ("behavior.manage", "Behavior Manage"),
    ("behavior.record", "Behavior Record"),
    ("behavior.edit", "Behavior Edit"),
    ("behavior.void", "Behavior Void"),
    ("behavior.configure", "Behavior Configure"),
    ("behavior.audit", "Behavior Audit"),
]

ENDPOINT_PERMISSIONS = {
    "admin.dashboard": "dashboard",
    "admin.students": "students",
    "admin.student_form": "students",
    "admin.delete_student": "students",
    "admin.toggle_student_lock": "students",
    "admin.import_students": "import",
    "admin.confirm_student_import": "import",
    "admin.student_import_template": "import",
    "admin.export_students": "export",
    "admin.results": "results",
    "admin.result_success_overlay_settings": "results",
    "admin.update_result_success_overlay_template": "results",
    "admin.update_result_success_overlay_labels": "results",
    "admin.activate_result_success_overlay_template": "results",
    "admin.update_result_success_overlay_timing": "results",
    "admin.save_results": "results",
    "admin.edit_result_set": "results",
    "admin.delete_result": "results",
    "admin.import_results": "import",
    "admin.confirm_result_import": "import",
    "admin.result_import_template": "import",
    "admin.export_results": "export",
    "admin.admin_print_report": "print",
    "admin.classes": "classes",
    "admin.delete_class": "classes",
    "admin.subjects": "subjects",
    "admin.delete_subject": "subjects",
    "admin.exams": "exams",
    "admin.delete_exam": "exams",
    "admin.toggle_exam": "publish_results",
    "admin.academic_years": "academic_years",
    "admin.switch_year": "academic_years",
    "admin.delete_academic_year": "academic_years",
    "admin.users": "users",
    "admin.schools": ("users", "system_settings"),
    "admin.school_settings": ("settings", "system_settings"),
    "admin.reset_user_password": "users",
    "admin.settings": ("settings", "system_settings"),
    "admin_advanced_results.update_top10_tunnel_teacher_settings": ("settings", "system_settings"),
    "admin_advanced_results.update_student_portal_access_global": ("settings", "system_settings"),
    "admin_advanced_results.save_student_portal_access_policy": ("settings", "system_settings"),
    "admin_advanced_results.delete_student_portal_access_policy": ("settings", "system_settings"),
    "admin_advanced_results.generate_student_portal_access_codes": ("settings", "system_settings"),
    "admin_advanced_results.save_student_portal_access_code": ("settings", "system_settings"),
    "admin_advanced_results.student_portal_access_code_status": ("settings", "system_settings"),
    "admin_advanced_results.approve_student_portal_access_codes": ("settings", "system_settings"),
    "admin.update_student_results_portal_visibility": "system_settings",
    "admin.update_student_results_announcement": "system_settings",
    "admin.delete_grade_scale": ("settings", "system_settings"),
    "admin.audit_logs": "system_settings",
    "admin.feedback_complaints": "settings",
    "admin.reply_feedback_complaint": "settings",
    "admin_attendance.dashboard": "attendance",
    "admin_attendance.history": "attendance",
    "admin_attendance.save": "attendance",
    "admin_attendance.bulk": "attendance",
    "admin_attendance.delete": "attendance",
    "admin_attendance.export_excel": ("attendance", "export"),
    "admin_attendance.export_pdf": ("attendance", "export"),
    "admin_attendance.print_sheet": ("attendance", "print"),
    "admin_id_cards.dashboard": "id_cards",
    "admin_id_cards.generate": "id_cards",
    "admin_id_cards.bulk_generate": "id_cards",
    "admin_id_cards.print_cards": ("id_cards", "print"),
    "admin_id_cards.export_pdf": ("id_cards", "export"),
    "admin_id_cards.appointment_letter": "id_cards",
    "admin_advanced_results.dashboard": ("advanced_results", "results"),
    "admin_advanced_results.new_dashboard": ("advanced_results", "results"),
    "admin_advanced_results.result_entry": "results",
    "admin_advanced_results.save_result_entry": "results",
    "admin_advanced_results.autosave_result_entry": "results",
    "admin_advanced_results.student_view": "results",
    "admin_advanced_results.students_management": "students",
    "admin_advanced_results.student_verification": "students",
    "admin_advanced_results.student_form": "students",
    "admin_advanced_results.delete_student": "students",
    "admin_advanced_results.toggle_student_lock": "students",
    "admin_advanced_results.import_students": "import",
    "admin_advanced_results.confirm_student_import": "import",
    "admin_advanced_results.student_import_template": "import",
    "admin_advanced_results.export_students": "export",
    "admin_advanced_results.bulk": "results",
    "admin_advanced_results.export_excel": ("advanced_results", "export"),
    "admin_teachers.dashboard": "teachers",
    "admin_teachers.teacher_notifications": "teachers",
    "admin_teachers.toggle_teacher_notification": "teachers",
    "admin_teachers.result_entry_setup": ("teachers", "results"),
    "admin_teachers.print_result_entry_assignment": ("teachers", "results"),
    "admin_teachers.result_entry_change_request": ("teachers", "results"),
    "admin_teachers.result_entry_history": ("teachers", "results"),
    "admin_teachers.delete_result_entry_history_event": "system_settings",
    "admin_teachers.export_result_entry_history": ("teachers", "results"),
    "admin_teachers.teacher_list": "teachers",
    "admin_teachers.teacher_form": "teachers",
    "admin_teachers.teacher_view": "teachers",
    "admin_teachers.delete_teacher": "teachers",
    "admin_teachers.teacher_permissions": "teachers",
    "admin_teachers.performance": "teachers",
    "admin_teachers.activity": "teachers",
    "admin_teachers.teacher_settings": "teachers",
    "admin_teachers.club_teams": "teachers",
    "admin_teachers.export_teachers": ("teachers", "export"),
    "admin_teachers.print_teachers": ("teachers", "print"),
    "academic_structure.index": "manage_academic_structure",
    "academic_structure.academic_levels": "manage_academic_structure",
    "academic_structure.academic_level_form": "manage_academic_structure",
    "academic_structure.delete_academic_level": "manage_academic_structure",
    "academic_structure.academic_classes": "manage_academic_structure",
    "academic_structure.academic_class_form": "manage_academic_structure",
    "academic_structure.delete_academic_class": "manage_academic_structure",
    "academic_structure.academic_sections": "manage_academic_structure",
    "academic_structure.academic_section_form": "manage_academic_structure",
    "academic_structure.delete_academic_section": "manage_academic_structure",
    "seat_arrangement.index": "seat_arrangement",
    "seat_arrangement.hall_list": "seat_arrangement",
    "seat_arrangement.hall_form": "seat_arrangement",
    "seat_arrangement.delete_hall": "seat_arrangement",
    "seat_arrangement.builder": "seat_arrangement",
    "seat_arrangement.generate": "seat_arrangement",
    "seat_arrangement.optimize": "seat_arrangement",
    "seat_arrangement.save": "seat_arrangement",
    "seat_arrangement.replace_seat": "seat_arrangement",
    "seat_arrangement.print": ("seat_arrangement", "print"),
    "seat_mixer.index": "seat_arrangement",
    "seat_mixer.api_create_hall": "seat_arrangement",
    "seat_mixer.api_add_version": "seat_arrangement",
    "seat_mixer.api_versions": "seat_arrangement",
    "seat_mixer.api_students": "seat_arrangement",
    "seat_mixer.api_version_data": "seat_arrangement",
    "seat_mixer.api_save": "seat_arrangement",
    "seat_mixer.api_version_history": "seat_arrangement",
    "seat_mixer.api_history_snapshot": "seat_arrangement",
    "seat_mixer.api_restore_history_snapshot": "seat_arrangement",
    "seat_mixer.api_delete_history_snapshot": "seat_arrangement",
    "seat_mixer.api_class_students": "seat_arrangement",
    "seat_mixer.print_arrangement": ("seat_arrangement", "print"),
    "finance.dashboard": "finance.view",
    "finance.receipt": "finance.view",
    "finance.configure": "finance.manage",
    "finance.create_fee_item": "finance.manage",
    "finance.create_fee_schedule_route": "finance.manage",
    "finance.issue_fee_schedule_route": "finance.post",
    "finance.issue_invoice": "finance.post",
    "finance.record_payment": "finance.post",
    "finance.create_invoice_adjustment": "finance.approve",
    "finance.refund_payment": "finance.approve",
    "behavior.dashboard": "behavior.view",
    "behavior.scope_api": "behavior.view",
    "behavior.create_subject": "behavior.configure",
    "behavior.delete_subject": "behavior.configure",
    "behavior.configuration": "behavior.configure",
    "behavior.delete_configuration": "behavior.configure",
    "behavior.sessions": "behavior.configure",
    "behavior.revise_session": "behavior.configure",
    "behavior.delete_session": "behavior.configure",
    "behavior.categories": "behavior.configure",
    "behavior.taxonomy": "behavior.configure",
    "behavior.delete_category": "behavior.configure",
    "behavior.subcategories": "behavior.configure",
    "behavior.delete_subcategory": "behavior.configure",
    "behavior.actions": "behavior.configure",
    "behavior.delete_action": "behavior.configure",
    "behavior.add_action_choice": "behavior.configure",
    "behavior.delete_action_choice": "behavior.configure",
    "behavior.attendance": "behavior.record",
    "behavior.void_attendance": "behavior.void",
    "behavior.bulk_void_attendance": "behavior.void",
    "behavior.restore_attendance": "behavior.void",
    "behavior.delete_attendance": "behavior.void",
    "behavior.update_attendance_status": "behavior.configure",
    "behavior.update_attendance_active_days": "behavior.configure",
    "behavior.grade_management": "behavior.configure",
    "behavior.delete_grade_scale": "behavior.configure",
    "behavior.students": "behavior.record",
    "behavior.bulk_events": "behavior.record",
    "behavior.bulk_duplicate_check": "behavior.record",
    "behavior.student_detail": "behavior.view",
    "behavior.events": "behavior.view",
    "behavior.event_detail": "behavior.view",
    "behavior.void": "behavior.void",
    "behavior.edit": "behavior.edit",
    "behavior.history": "behavior.view",
    "behavior.audit_history": "behavior.audit",
    "behavior.attendance_reports": "behavior.audit",
}


_ALL_PERMISSION_KEYS = {key for key, _label in PERMISSIONS}
_SCHOOL_ROLE_PERMISSIONS = {
    "platform_owner": _ALL_PERMISSION_KEYS,
    "school_owner": _ALL_PERMISSION_KEYS,
    "school_admin": _ALL_PERMISSION_KEYS - {"system_settings", "backup", "restore"},
    "finance_manager": {
        "dashboard", "students", "reports", "print", "finance.view", "finance.manage",
        "finance.post", "finance.approve", "finance.audit", "finance.close_period",
    },
    "cashier": {"dashboard", "students", "finance.view", "finance.post", "reports", "print"},
    "accountant": {
        "dashboard", "students", "reports", "print", "finance.view", "finance.manage",
        "finance.post", "finance.approve", "finance.audit",
    },
    "auditor": {"dashboard", "reports", "print", "finance.view", "finance.audit", "behavior.audit"},
}


def can(permission):
    if not current_user.is_authenticated:
        return False
    if current_user.role == "super_admin":
        return True
    membership = school_membership_for_user()
    if membership is None:
        return False
    # A teacher profile must not inherit school-admin powers merely because
    # the legacy migration gave it a school membership for continuity.
    teacher = getattr(current_user, "teacher_profile", None)
    if teacher and getattr(teacher, "is_active", False):
        return current_user.has_permission(permission)
    allowed = _SCHOOL_ROLE_PERMISSIONS.get(membership.role, set())
    return permission in allowed or current_user.has_permission(permission)


def permission_required(permission):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not can(permission):
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


def enforce_endpoint_permission():
    permission = ENDPOINT_PERMISSIONS.get(request.endpoint)
    if isinstance(permission, (tuple, list, set)):
        if not any(can(item) for item in permission):
            abort(403)
        return
    if permission and not can(permission):
        abort(403)
