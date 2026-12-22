"""Request-local workspace context for the Taysiir and SSN workspaces.

The legacy school data remains the default ``taysiir`` workspace.  SSN is an
explicit session choice so existing routes keep their current behavior until a
module has an SSN adapter and scope guard.
"""

from __future__ import annotations

from flask import has_request_context, session


WORKSPACE_TAYSIIR = "taysiir"
WORKSPACE_SSN = "ssn"
WORKSPACE_SESSION_KEY = "active_workspace"

WORKSPACES = {
    WORKSPACE_TAYSIIR: {
        "code": WORKSPACE_TAYSIIR,
        "label": "Taysiir International Schools",
        "short_label": "Taysiir",
        "icon": "fa-school",
        "tone": "blue",
    },
    WORKSPACE_SSN: {
        "code": WORKSPACE_SSN,
        "label": "SSN · Midowga Imtixaanka Dhexe",
        "short_label": "SSN",
        "icon": "fa-globe",
        "tone": "teal",
    },
}


def normalize_workspace(value: str | None) -> str:
    value = str(value or "").strip().lower()
    return value if value in WORKSPACES else WORKSPACE_TAYSIIR


def current_workspace() -> str:
    if not has_request_context():
        return WORKSPACE_TAYSIIR
    return normalize_workspace(session.get(WORKSPACE_SESSION_KEY))


def current_workspace_meta() -> dict:
    return dict(WORKSPACES[current_workspace()])


def available_workspaces() -> list[dict]:
    return [dict(item) for item in WORKSPACES.values()]


def set_current_workspace(value: str) -> str:
    workspace = normalize_workspace(value)
    if has_request_context():
        session[WORKSPACE_SESSION_KEY] = workspace
        session.modified = True
    return workspace


def is_workspace(value: str) -> bool:
    return current_workspace() == normalize_workspace(value)
