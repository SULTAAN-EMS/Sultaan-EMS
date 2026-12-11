"""Generate a reproducible sample report using only the attached reference PDF data."""

from datetime import date
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE_SPEC = importlib.util.spec_from_file_location("tis_report_theme", ROOT / "app" / "report_theme.py")
REPORT_THEME = importlib.util.module_from_spec(MODULE_SPEC)
MODULE_SPEC.loader.exec_module(REPORT_THEME)
build_attendance_report_pdf = REPORT_THEME.build_attendance_report_pdf


def _subject(name, status):
    return {"name": name, "status": status}


def _event(day, session, subjects):
    return {
        "date": f"2026-{day[0:2]}-{day[2:4]}",
        "session": session,
        "hall": "CUSUB",
        "level_name": "Dugsi Sare",
        "class_name": "Form 1",
        "subjects": [_subject(name, status) for name, status in subjects],
    }


students = [
    {
        "full_name": "Asha Khalid Ibrahim Dirie", "student_code": "TIS015", "level_name": "Dugsi Sare", "class_name": "Form 1",
        "routine_events": [
            _event("0929", "Fadhiga 1aad", [("English", "present")]),
            _event("0930", "Maadada 2aad · 8:54 PM", [("Tarbiyo", "present")]),
            _event("1001", "Maadada 3aad · 8:57 PM", [("Taariikh", "late")]),
        ],
        "exception_events": [
            _event("0929", "Fadhiga 1aad", [("Soomaali", "sick"), ("اللغة العربية", "emergency")]),
            _event("0930", "Maadada 2aad · 8:54 PM", [("Xisaab", "absent")]),
            _event("1001", "Maadada 3aad · 8:57 PM", [("Juqraafi", "emergency")]),
        ],
        "unmarked_events": [],
    },
    {
        "full_name": "Ayan Adan Mohamud Warsame", "student_code": "TIS017", "level_name": "Dugsi Sare", "class_name": "Form 1",
        "routine_events": [
            _event("0929", "Fadhiga 1aad", [("English", "present")]),
            _event("0930", "Maadada 2aad · 8:54 PM", [("Xisaab", "present"), ("Tarbiyo", "present")]),
        ],
        "exception_events": [_event("0929", "Fadhiga 1aad", [("Soomaali", "absent"), ("اللغة العربية", "emergency")])],
        "unmarked_events": [_event("1001", "Maadada 3aad · 8:57 PM", [("Juqraafi", "unmarked"), ("Taariikh", "unmarked")])],
    },
    {
        "full_name": "Cabdiraxmaan Cabdiraxiim Maxamed Maxamuud", "student_code": "44", "level_name": "Dugsi Sare", "class_name": "Form 1",
        "routine_events": [
            _event("0929", "Fadhiga 1aad", [("Soomaali", "present"), ("اللغة العربية", "late")]),
            _event("0930", "Maadada 2aad · 8:54 PM", [("Xisaab", "present"), ("Tarbiyo", "present")]),
        ],
        "exception_events": [_event("0929", "Fadhiga 1aad", [("English", "absent")])],
        "unmarked_events": [_event("1001", "Maadada 3aad · 8:57 PM", [("Juqraafi", "unmarked"), ("Taariikh", "unmarked")])],
    },
    {
        "full_name": "Faiza Jama Bashir Ibrahim", "student_code": "TIS005", "level_name": "Dugsi Sare", "class_name": "Form 1",
        "routine_events": [
            _event("0929", "Fadhiga 1aad", [("English", "present"), ("اللغة العربية", "present")]),
            _event("0930", "Maadada 2aad · 8:54 PM", [("Xisaab", "present"), ("Tarbiyo", "present")]),
        ],
        "exception_events": [_event("0929", "Fadhiga 1aad", [("Soomaali", "absent")])],
        "unmarked_events": [_event("1001", "Maadada 3aad · 8:57 PM", [("Juqraafi", "unmarked"), ("Taariikh", "unmarked")])],
    },
    {
        "full_name": "Faiza Mohamed Adan Abdirizak", "student_code": "TIS013", "level_name": "Dugsi Sare", "class_name": "Form 1",
        "routine_events": [
            _event("0929", "Fadhiga 1aad", [("English", "present")]),
            _event("0930", "Maadada 2aad · 8:54 PM", [("Xisaab", "present"), ("Tarbiyo", "present")]),
        ],
        "exception_events": [_event("0929", "Fadhiga 1aad", [("Soomaali", "excused"), ("اللغة العربية", "emergency")])],
        "unmarked_events": [_event("1001", "Maadada 3aad · 8:57 PM", [("Juqraafi", "unmarked"), ("Taariikh", "unmarked")])],
    },
]


def _group_rows(group_name):
    output = []
    for student in students:
        events = student[group_name]
        if events:
            output.append({key: student[key] for key in ("full_name", "student_code", "level_name", "class_name")} | {"events": events})
    return output


day_totals = [
    {"date": "2026-09-29", "sessions": 1, "students": 5, "slots": 15, "marked": 15, "present": 6, "late": 1, "absent": 3, "excused": 1, "sick": 1, "emergency": 3, "unmarked": 0, "absent_students": 3},
    {"date": "2026-09-30", "sessions": 1, "students": 5, "slots": 10, "marked": 10, "present": 9, "late": 0, "absent": 1, "excused": 0, "sick": 0, "emergency": 0, "unmarked": 0, "absent_students": 1},
    {"date": "2026-10-01", "sessions": 1, "students": 5, "slots": 10, "marked": 2, "present": 0, "late": 1, "absent": 0, "excused": 0, "sick": 0, "emergency": 1, "unmarked": 8, "absent_students": 0},
]

report = {
    "year": "2026-2027",
    "exam_name": "Imtixaan Bileedka 1aad",
    "start_date": "Talaado, Sebteembar 29, 2026",
    "end_date": "Khamiis, Oktoober 1, 2026",
    "hall_label": "CUSUB",
    "hall_count": 1,
    "session_count": 3,
    "totals": {
        "sessions": 3, "students": 15, "slots": 35, "marked": 27,
        "present": 15, "late": 2, "absent": 4, "absent_students": 4,
        "excused": 1, "sick": 1, "emergency": 4, "unmarked": 8,
    },
    "hall_totals": [{
        "hall": "CUSUB", "sessions": 3, "students": 15, "slots": 35, "marked": 27,
        "present": 15, "late": 2, "absent": 4, "absent_students": 4,
        "excused": 1, "sick": 1, "emergency": 4, "unmarked": 8,
    }],
    "day_totals": day_totals,
    "routine_students": _group_rows("routine_events"),
    "exception_students": _group_rows("exception_events"),
    "unmarked_students": _group_rows("unmarked_events"),
}

context = {"report": report, "today": date(2026, 11, 7), "settings": {"school_name_so": "DUGSIYADA CAALAMIGA AH EE TAYSIIR"}}
pdf = build_attendance_report_pdf(context)
output = ROOT / "output" / "pdf" / "tis-attendance-reference-data.pdf"
output.parent.mkdir(parents=True, exist_ok=True)
output.write_bytes(pdf)
print(output)
