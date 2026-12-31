"""Session-cookie isolation for the separate Sultaan EMS portals.

Every portal uses Flask's normal signed session, but each portal gets a
different cookie name.  This keeps Flask-Login state and Flask-WTF's CSRF
secret in the same portal session without allowing a login in one tab to
replace the session used by another portal tab.
"""

from flask import has_request_context, request
from flask.sessions import SecureCookieSessionInterface


PORTAL_SESSION_COOKIE_CONFIG = (
    ("/admin", "ADMIN_SESSION_COOKIE_NAME", "sultaan_admin_session"),
    ("/teacher", "TEACHER_SESSION_COOKIE_NAME", "sultaan_teacher_session"),
    ("/exam-review", "REVIEWER_SESSION_COOKIE_NAME", "sultaan_reviewer_session"),
    ("/exam-print", "PRINTER_SESSION_COOKIE_NAME", "sultaan_printer_session"),
    ("/ssn", "SSN_SESSION_COOKIE_NAME", "sultaan_ssn_session"),
    ("/invigilator", "INVIGILATOR_SESSION_COOKIE_NAME", "sultaan_invigilator_session"),
)


def _path_matches(path, prefix):
    return path == prefix or path.startswith(f"{prefix}/")


class PortalScopedSessionInterface(SecureCookieSessionInterface):
    """Use a host-wide but portal-specific signed session cookie."""

    def get_cookie_name(self, app):
        if has_request_context():
            path = request.path or "/"
            for prefix, config_key, fallback in PORTAL_SESSION_COOKIE_CONFIG:
                if _path_matches(path, prefix):
                    return app.config.get(config_key, fallback)
        return app.config.get("SESSION_COOKIE_NAME", "session")
