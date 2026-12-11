"""Legacy single-school compatibility helpers.

The application currently runs in one configured school. These helpers keep
older notification and audit call sites compatible without creating a tenant
lookup, school switcher, or extra database query on every request.
"""


def current_school_id(user=None):
    """Return no tenant scope in the legacy single-school deployment."""
    return None


def school_membership_for_user(school_id=None, user=None):
    return None


def active_school(user=None):
    return None


def accessible_schools(user=None):
    return []


def school_for_user(school_id, user=None):
    return None


def set_active_school(school_id, user=None):
    raise LookupError("School switching is not enabled in the single-school deployment")


def require_active_school(user=None):
    return None


def resolve_public_school():
    return None


def install_tenant_events():
    """No-op retained for compatibility with old local scripts."""
    return None
