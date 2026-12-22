"""CSV/XLSX import and validation for isolated SSN candidates."""

import csv
import io
import re
import unicodedata
from dataclasses import dataclass

from openpyxl import load_workbook

from . import db
from .ssn_exam_models import SsnCandidateImportBatch, SsnExamCandidate
from .ssn_exam_service import create_external_snapshot


MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_IMPORT_ROWS = 2000
# SSN exams may include any number of participating schools.
MAX_SCHOOLS_PER_EXAM = None
HEADER_ALIASES = {
    "full_name": {"full_name", "name", "student_name", "magac", "magaca", "magaca_ardayga", "student"},
    "mother_name": {"mother_name", "mother", "mother_full_name", "magaca_hooyada", "hooyo"},
    "phone": {"phone", "phone_number", "mobile", "mobile_number", "telefoon", "teleefan", "teleefanka", "lambarka_telefoonka"},
    "external_reference": {"reference", "external_reference", "student_code", "student_id", "id", "id_number", "lambar", "lambarka"},
    "level_label": {"level", "level_label", "heer", "heerka", "stage"},
    "class_label": {"class", "class_name", "class_label", "fasal", "fasalka", "fasalka_ardayga"},
    "section_label": {"section", "section_label", "qeyb", "qayb", "qeybta"},
    "gender": {"gender", "sex", "jinsi", "jinsiga", "wiil_gabar"},
}


@dataclass
class ImportResult:
    rows: list
    errors: list


def _normalise_header(value):
    value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    value = value.strip().lower().replace("-", "_").replace("/", "_")
    return re.sub(r"[^a-z0-9_]+", "_", value).strip("_")


def _headers(fieldnames):
    result = {}
    for index, raw in enumerate(fieldnames or []):
        normal = _normalise_header(raw)
        for canonical, aliases in HEADER_ALIASES.items():
            if normal in aliases and canonical not in result:
                result[canonical] = index
    return result


def _cell(row, index):
    if index is None or index >= len(row):
        return ""
    return str(row[index] or "").strip()


def _allowed_level(level, class_label):
    value = f"{level} {class_label}".lower().replace("-", " ")
    if re.search(r"\bform\s*4\b|\b4aad\b|\bgrade\s*12\b", value):
        return "Form 4"
    if re.search(r"\bgrade\s*8\b|\b8aad\b|\bclass\s*8\b", value):
        return "Grade 8"
    return None


def _normalise_gender(value):
    normalized = str(value or "").strip().casefold()
    if normalized in {"male", "m", "boy", "boys", "wiil", "wiilal", "lab"}:
        return "Male"
    if normalized in {"female", "f", "girl", "girls", "gabar", "gabdho", "dhedig"}:
        return "Female"
    return None


def normalise_person_name(value):
    """Collapse whitespace and title-case every name part consistently."""
    words = " ".join(str(value or "").split()).split(" ")
    return " ".join(word[:1].upper() + word[1:].lower() for word in words if word)


def validate_candidate_fields(*, full_name, external_reference, level_label, class_label, section_label=None, gender=None, mother_name=None, require_mother_name=False):
    """Validate one school-submitted candidate using the SSN scope rules."""
    full_name = normalise_person_name(full_name)
    mother_name = normalise_person_name(mother_name)
    external_reference = str(external_reference or "").strip()
    level_label = str(level_label or "").strip()
    class_label = str(class_label or "").strip()
    section_label = str(section_label or "").strip() or None
    raw_gender = str(gender or "").strip()
    normalized_gender = _normalise_gender(raw_gender)
    errors = []
    if not full_name:
        errors.append("magac ma leh")
    elif len(full_name.split()) < 4:
        errors.append("magaca waa inuu ka koobnaadaa ugu yaraan 4 magac")
    if not mother_name:
        if require_mother_name:
            errors.append("magaca hooyada ma leh")
    elif len(mother_name.split()) < 3:
        errors.append("magaca hooyadu waa inuu ka koobnaadaa ugu yaraan 3 magac")
    if not class_label:
        errors.append("fasal ma leh")
    canonical_level = _allowed_level(level_label, class_label)
    if not canonical_level:
        errors.append("heerku ma aha Form 4 ama Grade 8")
    if raw_gender and not normalized_gender:
        errors.append("jinsigu waa inuu noqdaa Wiil ama Gabar")
    if len(full_name) > 220 or len(mother_name) > 220 or len(external_reference) > 100 or len(class_label) > 100:
        errors.append("qoraalku wuxuu ka dheer yahay xadka la oggol yahay")
    return {
        "full_name": full_name,
        "mother_name": mother_name,
        "external_reference": external_reference,
        "level_label": canonical_level or level_label,
        "class_label": class_label,
        "section_label": section_label,
        "gender": normalized_gender,
    }, errors


def parse_candidate_file(file_storage, *, require_mother_name=False):
    filename = (file_storage.filename or "").strip()
    extension = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if extension not in {"csv", "xlsx"}:
        return ImportResult([], ["File-ku waa inuu noqdaa CSV ama XLSX."])
    payload = file_storage.stream.read(MAX_IMPORT_BYTES + 1)
    if len(payload) > MAX_IMPORT_BYTES:
        return ImportResult([], ["File-ku wuxuu ka weyn yahay 5 MB."])
    try:
        if extension == "csv":
            data = list(csv.reader(io.StringIO(payload.decode("utf-8-sig"))))
        else:
            workbook = load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
            data = [[cell.value for cell in row] for row in workbook.active.iter_rows()]
            workbook.close()
    except Exception:
        return ImportResult([], ["File-ka lama akhrin karin. Hubi in CSV/XLSX-ku sax yahay."])
    if not data or not data[0]:
        return ImportResult([], ["File-ku waa madhan yahay."])
    field_map = _headers(data[0])
    required = {"full_name", "gender", "level_label", "class_label"}
    if require_mother_name:
        required.add("mother_name")
    missing = sorted(required - set(field_map))
    if missing:
        return ImportResult([], ["Columns-ka ka maqan: " + ", ".join(missing) + "."])
    if len(data) - 1 > MAX_IMPORT_ROWS:
        return ImportResult([], [f"File-ku wuxuu ka badan yahay {MAX_IMPORT_ROWS} arday."])

    rows, errors, seen = [], [], set()
    for row_number, row in enumerate(data[1:], start=2):
        if not any(str(value or "").strip() for value in row):
            continue
        full_name = normalise_person_name(_cell(row, field_map.get("full_name")))
        mother_name = normalise_person_name(_cell(row, field_map.get("mother_name")))
        phone = _cell(row, field_map.get("phone"))
        reference = _cell(row, field_map.get("external_reference"))
        level = _cell(row, field_map.get("level_label"))
        class_label = _cell(row, field_map.get("class_label"))
        section = _cell(row, field_map.get("section_label")) or None
        gender = _cell(row, field_map.get("gender"))
        normalized_gender = _normalise_gender(gender)
        row_errors = []
        if not full_name:
            row_errors.append("magac ma leh")
        elif len(full_name.split()) < 4:
            row_errors.append("magaca waa inuu ka koobnaadaa ugu yaraan 4 magac")
        if not mother_name:
            if require_mother_name:
                row_errors.append("magaca hooyada ma leh")
        elif len(mother_name.split()) < 3:
            row_errors.append("magaca hooyadu waa inuu ka koobnaadaa ugu yaraan 3 magac")
        if not class_label:
            row_errors.append("fasal ma leh")
        if not normalized_gender:
            row_errors.append("jinsigu waa inuu noqdaa Wiil ama Gabar")
        canonical_level = _allowed_level(level, class_label)
        if not canonical_level:
            row_errors.append("heerku ma aha Form 4 ama Grade 8")
        reference_key = reference.casefold()
        if reference_key and reference_key in seen:
            row_errors.append("reference-ku file-ka ayuu ku soo noqday")
        if reference_key:
            seen.add(reference_key)
        if len(full_name) > 220 or len(mother_name) > 220 or len(reference) > 100 or len(class_label) > 100:
            row_errors.append("qoraalku wuxuu ka dheer yahay xadka la oggol yahay")
        if row_errors:
            errors.append(f"Row {row_number}: " + "; ".join(row_errors))
            continue
        rows.append({"full_name": full_name, "mother_name": mother_name, "phone": phone, "external_reference": reference, "level_label": canonical_level, "class_label": class_label, "section_label": section, "gender": normalized_gender})
    if not rows and not errors:
        errors.append("File-ku ma laha rows arday oo la akhrin karo.")
    return ImportResult(rows, errors)


def validate_against_exam(exam, rows):
    existing = {
        value.casefold()
        for value, in db.session.query(SsnExamCandidate.external_reference)
        .filter(SsnExamCandidate.exam_id == exam.id)
        .all()
        if value
    }
    return [
        f"Reference {row['external_reference']} hore ayuu SSN exam-kan ugu jiraa."
        for row in rows
        if (row.get("external_reference") or "").casefold() in existing
        and (row.get("external_reference") or "").strip()
    ]


def import_candidate_rows(*, exam, exam_school, rows, source_type, imported_by_id=None, filename=None):
    batch = SsnCandidateImportBatch(exam_id=exam.id, school_id=exam_school.school_id, source_type=source_type, original_filename=filename, row_count=len(rows), status="validated", imported_by_id=imported_by_id)
    db.session.add(batch)
    db.session.flush()
    for row in rows:
        candidate = create_external_snapshot(exam=exam, exam_school=exam_school, full_name=row["full_name"], mother_name=row.get("mother_name"), phone=row.get("phone"), external_reference=row["external_reference"], level_label=row["level_label"], class_label=row["class_label"], section_label=row.get("section_label"), gender=row.get("gender"))
        candidate.import_batch_id = batch.id
    batch.status = "imported"
    return batch
