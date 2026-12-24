"""CSV/XLSX import and validation for isolated SSN candidates."""

import csv
import hashlib
import io
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from urllib.request import urlopen

from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.drawing.image import Image as ExcelImage
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.workbook.defined_name import DefinedName

from . import db
from .ssn_exam_models import SsnCandidateImportBatch, SsnExamCandidate
from .ssn_exam_service import create_external_snapshot


MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_IMPORT_ROWS = 2000
TEMPLATE_ROWS = 300
# SSN exams may include any number of participating schools.
MAX_SCHOOLS_PER_EXAM = None
SSN_LEVEL_SECONDARY = "Dugsi Sare"
SSN_LEVEL_MIDDLE = "Dugsi Dhexe"
SSN_CLASS_FORM4 = "Form 4"
SSN_CLASS_GRADE8 = "8aad"
HEADER_ALIASES = {
    "serial_no": {"s_no", "serial_no", "row_no", "no", "number"},
    "full_name": {"full_name", "name", "student_name", "magac", "magaca", "magaca_ardayga", "student"},
    "mother_name": {"mother_name", "mother", "mother_full_name", "magaca_hooyada", "hooyo"},
    "phone": {"phone", "phone_number", "mobile", "mobile_number", "telefoon", "teleefan", "teleefanka", "lambarka_telefoonka"},
    "external_reference": {"reference", "external_reference", "student_code", "student_id", "id", "id_number", "lambar", "lambarka"},
    "level_label": {"level", "level_label", "heer", "heerka", "stage"},
    "class_label": {"class", "class_name", "class_label", "class_fasal", "class_fasalka", "fasal", "fasalka", "fasalka_ardayga"},
    "section_label": {"section", "section_label", "qeyb", "qayb", "qeybta"},
    "gender": {"gender", "sex", "jinsi", "jinsiga", "wiil_gabar"},
}


@dataclass
class ImportResult:
    rows: list
    errors: list
    content_hash: str | None = None


def build_import_summary(rows, *, duplicate_count=0):
    """Return the compact, display-ready summary for a successful SSN import."""
    rows = list(rows or [])
    duplicate_count = max(int(duplicate_count or 0), 0)
    new_count = max(len(rows) - duplicate_count, 0)

    def group_stats(class_label):
        group = [row for row in rows if row.get("class_label") == class_label]
        return {
            "total": len(group),
            "boys": sum(1 for row in group if row.get("gender") == "Male"),
            "girls": sum(1 for row in group if row.get("gender") == "Female"),
        }

    form4 = group_stats(SSN_CLASS_FORM4)
    grade8 = group_stats(SSN_CLASS_GRADE8)
    return {
        "total": len(rows),
        "new": new_count,
        "duplicates": duplicate_count,
        "status": "Dhammaan cusub" if duplicate_count == 0 else "Waxaa jira duplicates",
        "form4": form4,
        "grade8": grade8,
    }


def _normalise_header(value):
    value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    value = value.strip().lower().replace("-", "_").replace("/", "_")
    value = re.sub(r"[^a-z0-9_]+", "_", value)
    return re.sub(r"_+", "_", value).strip("_")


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


def _compact_label(value):
    value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def _class_scope(value):
    """Return the SSN level and canonical class represented by a class value."""
    compact = _compact_label(value)
    # SSN has one class per level. Keep section variants such as "Form 4-A"
    # and unrelated legacy/Taysiir classes out of the isolated SSN roster.
    if compact in {"form 4", "form four", "f 4", "f4", "4aad", "12 aad", "12aad", "grade 12"}:
        return SSN_LEVEL_SECONDARY, SSN_CLASS_FORM4
    if compact in {"grade 8", "8 aad", "8aad", "class 8", "g 8", "g8", "8th"}:
        return SSN_LEVEL_MIDDLE, SSN_CLASS_GRADE8
    return None, None


def normalise_level_class(level, class_label):
    """Keep SSN level and class as two separate canonical values.

    Legacy files sometimes put ``Form 4`` or ``Grade 8`` in the level column;
    those values are accepted only as compatibility aliases and are moved to
    their correct level/class pair.
    """
    raw_level = str(level or "").strip()
    raw_class = str(class_label or "").strip()
    level_token = _compact_label(raw_level)
    if level_token in {"dugsi sare", "secondary", "senior secondary", "high school"}:
        level_from_value = SSN_LEVEL_SECONDARY
    elif level_token in {"dugsi dhexe", "dugsi dhexe dhexe", "primary", "middle school", "intermediate"}:
        level_from_value = SSN_LEVEL_MIDDLE
    else:
        level_from_value, _ = _class_scope(raw_level)

    class_from_value_level, canonical_class = _class_scope(raw_class)
    if not level_from_value:
        level_from_value = class_from_value_level
    if not canonical_class:
        return None, None
    if level_from_value != class_from_value_level:
        return None, None
    return level_from_value, canonical_class


def is_secondary_level(value):
    return _compact_label(value) in {"dugsi sare", "secondary", "senior secondary", "high school", "form 4"}


def is_middle_level(value):
    return _compact_label(value) in {"dugsi dhexe", "primary", "middle school", "intermediate", "grade 8", "8aad"}


def _allowed_level(level, class_label):
    """Compatibility wrapper used by older SSN callers."""
    canonical_level, _canonical_class = normalise_level_class(level, class_label)
    return canonical_level


def _normalise_gender(value):
    normalized = str(value or "").strip().casefold()
    if normalized in {"male", "m", "boy", "boys", "wiil", "wiilal", "lab"}:
        return "Male"
    if normalized in {"female", "f", "girl", "girls", "gabar", "gabdho", "dhedig"}:
        return "Female"
    return None


def normalise_phone(value):
    """Accept common Somali phone formats while preserving other international numbers."""
    raw = str(value or "").strip()
    digits = re.sub(r"\D+", "", raw)
    if not digits:
        return ""
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("252"):
        digits = digits[3:]
    if digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 9:
        return f"+252 {digits[:2]} {digits[2:]}"
    return f"+{digits}" if raw.startswith("+") else digits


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
    canonical_level, canonical_class = normalise_level_class(level_label, class_label)
    if not canonical_level:
        errors.append("Heerka iyo fasalku ma waafaqaan: Dugsi Sare → Form 4, Dugsi Dhexe → 8aad")
    if raw_gender and not normalized_gender:
        errors.append("jinsigu waa inuu noqdaa Wiil ama Gabar")
    if len(full_name) > 220 or len(mother_name) > 220 or len(external_reference) > 100 or len(class_label) > 100:
        errors.append("qoraalku wuxuu ka dheer yahay xadka la oggol yahay")
    return {
        "full_name": full_name,
        "mother_name": mother_name,
        "external_reference": external_reference,
        "level_label": canonical_level or level_label,
        "class_label": canonical_class or class_label,
        "section_label": section_label,
        "gender": normalized_gender,
    }, errors


def parse_candidate_file(file_storage, *, require_mother_name=False, require_phone=False):
    filename = (file_storage.filename or "").strip()
    extension = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if extension not in {"csv", "xlsx"}:
        return ImportResult([], ["File-ku waa inuu noqdaa CSV ama XLSX."])
    payload = file_storage.stream.read(MAX_IMPORT_BYTES + 1)
    if len(payload) > MAX_IMPORT_BYTES:
        return ImportResult([], ["File-ku wuxuu ka weyn yahay 5 MB."])
    content_hash = hashlib.sha256(payload).hexdigest()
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
    header_index = None
    field_map = {}
    for index, header_row in enumerate(data[:12]):
        candidate_map = _headers(header_row)
        if {"full_name", "gender", "level_label", "class_label"}.issubset(candidate_map):
            header_index = index
            field_map = candidate_map
            break
    if header_index is None:
        field_map = _headers(data[0])
    required = {"full_name", "gender", "level_label", "class_label"}
    if require_mother_name:
        required.add("mother_name")
    if require_phone:
        required.add("phone")
    missing = sorted(required - set(field_map))
    if missing:
        return ImportResult([], ["Columns-ka ka maqan: " + ", ".join(missing) + "."])
    serial_index = field_map.get("serial_no")
    data_start = header_index + 1 if header_index is not None else 1
    def row_has_candidate_data(row):
        return any(
            str(value or "").strip()
            for index, value in enumerate(row)
            if index != serial_index
        )
    populated_rows = [
        row for row in data[data_start:]
        if row_has_candidate_data(row)
    ]
    if len(populated_rows) > MAX_IMPORT_ROWS:
        return ImportResult([], [f"File-ku wuxuu ka badan yahay {MAX_IMPORT_ROWS} arday."])

    rows, errors, seen = [], [], set()
    for row_number, row in enumerate(data[(header_index + 1 if header_index is not None else 1):], start=(header_index + 2 if header_index is not None else 2)):
        if not row_has_candidate_data(row):
            continue
        full_name = normalise_person_name(_cell(row, field_map.get("full_name")))
        mother_name = normalise_person_name(_cell(row, field_map.get("mother_name")))
        phone = normalise_phone(_cell(row, field_map.get("phone")))
        reference = _cell(row, field_map.get("external_reference"))
        level = _cell(row, field_map.get("level_label"))
        class_label = _cell(row, field_map.get("class_label"))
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
        if require_phone and not phone:
            row_errors.append("teleefanka ma leh")
        if not class_label:
            row_errors.append("fasal ma leh")
        if not normalized_gender:
            row_errors.append("jinsigu waa inuu noqdaa Wiil ama Gabar")
        canonical_level, canonical_class = normalise_level_class(level, class_label)
        if not canonical_level:
            row_errors.append("Heerka iyo fasalku ma waafaqaan: Dugsi Sare → Form 4, Dugsi Dhexe → 8aad")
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
        rows.append({"full_name": full_name, "mother_name": mother_name, "phone": phone, "external_reference": reference, "level_label": canonical_level, "class_label": canonical_class, "section_label": None, "gender": normalized_gender})
    if not rows and not errors:
        errors.append("File-ku ma laha rows arday oo la akhrin karo.")
    return ImportResult(rows, errors, content_hash)


def _dedupe_text(value):
    value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    return " ".join(value.casefold().split())


def _candidate_exact_key(*, full_name, mother_name, phone, gender, level_label, class_label):
    return (
        _dedupe_text(full_name),
        _dedupe_text(mother_name),
        _dedupe_text(normalise_phone(phone)),
        _dedupe_text(gender),
        _dedupe_text(level_label),
        _dedupe_text(class_label),
    )


def _candidate_identity_key(*, full_name, mother_name, gender):
    return (_dedupe_text(full_name), _dedupe_text(mother_name), _dedupe_text(gender))


def validate_against_exam(exam, rows, *, exam_school_id=None):
    query = SsnExamCandidate.query.filter_by(exam_id=exam.id)
    if exam_school_id is not None:
        query = query.filter_by(exam_school_id=exam_school_id)
    existing_candidates = query.all()
    existing_references = {
        candidate.external_reference.casefold()
        for candidate in existing_candidates
        if candidate.external_reference
    }
    existing_exact_keys = {
        _candidate_exact_key(
            full_name=candidate.full_name_snapshot,
            mother_name=candidate.mother_name_snapshot,
            phone=candidate.phone_snapshot,
            gender=candidate.gender_snapshot,
            level_label=candidate.level_label,
            class_label=candidate.class_label,
        )
        for candidate in existing_candidates
    }
    existing_identity_keys = {
        _candidate_identity_key(
            full_name=candidate.full_name_snapshot,
            mother_name=candidate.mother_name_snapshot,
            gender=candidate.gender_snapshot,
        )
        for candidate in existing_candidates
    }

    errors = []
    seen_references = set()
    seen_exact_keys = set()
    seen_identity_keys = set()
    for row in rows:
        reference = (row.get("external_reference") or "").strip().casefold()
        exact_key = _candidate_exact_key(
            full_name=row.get("full_name"),
            mother_name=row.get("mother_name"),
            phone=row.get("phone"),
            gender=row.get("gender"),
            level_label=row.get("level_label"),
            class_label=row.get("class_label"),
        )
        identity_key = _candidate_identity_key(
            full_name=row.get("full_name"),
            mother_name=row.get("mother_name"),
            gender=row.get("gender"),
        )
        label = row.get("full_name") or "Ardaygan"
        if reference and reference in existing_references:
            errors.append(f"Reference {row.get('external_reference')} hore ayuu SSN exam-kan ugu jiraa.")
        elif exact_key in existing_exact_keys:
            errors.append(f"{label} hore ayuu ugu jiraa SSN exam-kan; isla xogta mar labaad lama kaydinayo.")
        elif identity_key in existing_identity_keys:
            errors.append(f"{label} hore ayuu ugu jiraa SSN exam-kan; haddii xog la saxayo isticmaal Edit/Change Request, ha dib u import-gareyn.")
        elif reference and reference in seen_references:
            errors.append(f"Reference {row.get('external_reference')} file-ka ayuu ku soo noqday.")
        elif exact_key in seen_exact_keys or identity_key in seen_identity_keys:
            errors.append(f"{label} file-ka gudihiisa ayuu ku soo noqday.")
        if reference:
            seen_references.add(reference)
        seen_exact_keys.add(exact_key)
        seen_identity_keys.add(identity_key)
    return errors


def import_candidate_rows(*, exam, exam_school, rows, source_type, imported_by_id=None, filename=None, content_hash=None):
    batch = SsnCandidateImportBatch(exam_id=exam.id, school_id=exam_school.school_id, source_type=source_type, original_filename=filename, content_hash=content_hash, row_count=len(rows), status="validated", imported_by_id=imported_by_id)
    db.session.add(batch)
    db.session.flush()
    for row in rows:
        candidate = create_external_snapshot(exam=exam, exam_school=exam_school, full_name=row["full_name"], mother_name=row.get("mother_name"), phone=row.get("phone"), external_reference=row["external_reference"], level_label=row["level_label"], class_label=row["class_label"], section_label=row.get("section_label"), gender=row.get("gender"))
        candidate.import_batch_id = batch.id
    batch.status = "imported"
    return batch


def _template_logo_bytes(logo_path):
    """Read a local or remote SSN logo for embedding into the workbook."""
    if not logo_path:
        return None
    value = str(logo_path).strip().replace("\\", "/")
    try:
        if value.startswith(("http://", "https://")):
            return urlopen(value, timeout=5).read()
        from flask import current_app

        static_root = Path(current_app.static_folder)
        if value.startswith("/uploads/"):
            path = static_root / value.lstrip("/")
        elif value.startswith("/static/"):
            path = static_root / value[len("/static/"):]
        elif value.startswith("uploads/"):
            path = static_root / value
        else:
            path = static_root / value.lstrip("/")
        return path.read_bytes()
    except Exception:
        return None


def _add_template_logo(sheet, logo_path):
    payload = _template_logo_bytes(logo_path)
    if not payload:
        return False
    try:
        image = ExcelImage(io.BytesIO(payload))
        max_size = 42
        scale = min(max_size / max(image.width, 1), max_size / max(image.height, 1))
        image.width = max(1, int(image.width * scale))
        image.height = max(1, int(image.height * scale))
        sheet.add_image(image, "A1")
        return True
    except Exception:
        return False


def create_ssn_candidate_template(*, organization_name=None, organization_logo_path=None, school_name=None, exam_title=None):
    """Build the polished, dropdown-driven SSN candidate workbook."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Ardayda SSN"
    instructions = workbook.create_sheet("Tilmaamaha")
    examples = workbook.create_sheet("Tusaale")
    lists = workbook.create_sheet("Lists")

    navy = "0B2E59"
    teal = "0F8B83"
    sky = "EAF4FB"
    mint = "E8F8F3"
    gold = "FFF5D9"
    ink = "102A43"
    muted = "627D98"
    line = "C9DCE8"
    white = "FFFFFF"
    thin = Side(style="thin", color=line)
    school_edge = Side(style="medium", color=teal)
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    school_border = Border(left=school_edge, right=school_edge, top=school_edge, bottom=school_edge)
    header_fill = PatternFill("solid", fgColor=navy)
    title_fill = PatternFill("solid", fgColor=navy)
    subtitle_fill = PatternFill("solid", fgColor=teal)
    school_band_fill = PatternFill("solid", fgColor="DDF7F0")
    soft_fill = PatternFill("solid", fgColor=sky)
    mint_fill = PatternFill("solid", fgColor=mint)
    input_fill = PatternFill("solid", fgColor="FBFEFF")
    alternate_input_fill = PatternFill("solid", fgColor="F5FAFD")
    warning_fill = PatternFill("solid", fgColor=gold)

    sheet.sheet_view.showGridLines = False
    sheet.sheet_view.zoomScale = 90
    sheet["A1"] = "SSN"
    sheet["A1"].font = Font(name="Aptos Display", size=14, bold=True, color=white)
    sheet["A1"].fill = title_fill
    sheet["A1"].alignment = Alignment(horizontal="center", vertical="center")
    sheet["A1"].border = border
    sheet.merge_cells("B1:G1")
    sheet["B1"] = (organization_name or "SSN · Midowga Imtixaanka Dhexe").upper()
    sheet["B1"].font = Font(name="Aptos Display", size=16, bold=True, color=white)
    sheet["B1"].fill = title_fill
    sheet["B1"].alignment = Alignment(horizontal="left", vertical="center")
    _add_template_logo(sheet, organization_logo_path)
    sheet.row_dimensions[1].height = 46
    sheet.merge_cells("A2:G2")
    sheet["A2"] = "SSN · DIIWAANGELINTA ARDAYDA"
    sheet["A2"].font = Font(name="Aptos", size=10, color=white, italic=True)
    sheet["A2"].fill = subtitle_fill
    sheet["A2"].alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[2].height = 29
    sheet.merge_cells("A3:G3")
    school_display = school_name or "Dugsiga: waxaa lagu dooranayaa marka file-ka la upload-gareynayo"
    exam_display = f" · {exam_title}" if exam_title else ""
    sheet["A3"] = f"{school_display}{exam_display}"
    sheet["A3"].font = Font(name="Aptos Display", size=15, bold=True, color=navy)
    sheet["A3"].fill = school_band_fill
    sheet["A3"].border = school_border
    sheet["A3"].alignment = Alignment(horizontal="center", wrap_text=True, vertical="center")
    sheet.row_dimensions[3].height = 38
    sheet.merge_cells("A4:G4")
    sheet["A4"] = "Xog waajib ah: Magaca ardayga ugu yaraan 4 magac · Magaca hooyada ugu yaraan 3 magac · Teleefan · Jinsi · Level · Class"
    sheet["A4"].font = Font(name="Aptos", size=9, color=muted, italic=True)
    sheet["A4"].alignment = Alignment(horizontal="center", wrap_text=True, vertical="center")
    sheet["A4"].fill = soft_fill
    sheet.row_dimensions[4].height = 28
    headers = ["S. No.", "Magaca Ardayga", "Magaca Hooyada", "Teleefanka", "Jinsiga", "Level", "Class / Fasalka"]
    for column, value in enumerate(headers, start=1):
        cell = sheet.cell(row=5, column=column, value=value)
        cell.font = Font(name="Aptos", size=10, bold=True, color=white)
        cell.fill = header_fill
        cell.border = border
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    sheet.row_dimensions[5].height = 31
    comments = {
        "A5": "Lambarka safka. Wuxuu si automatic ah u noqdaa 1, 2, 3... marka xogta la buuxiyo.",
        "B5": "Magaca oo buuxa. Ugu yaraan 4 magac.",
        "C5": "Magaca hooyada. Ugu yaraan 3 magac.",
        "D5": "Tusaale: +252 61 0000000, 0610000000 ama 610000000.",
        "E5": "Ka dooro Wiil ama Gabar.",
        "F5": "Tani waa LEVEL, ma aha fasal. Ka dooro Dugsi Sare ama Dugsi Dhexe.",
        "G5": "Tani waa CLASS/FASAL. Doorashadu waxay ku xiran tahay Level-ka.",
    }
    for coordinate, text in comments.items():
        sheet[coordinate].comment = Comment(text, "SSN")

    widths = {"A": 10, "B": 42, "C": 38, "D": 20, "E": 14, "F": 20, "G": 22}
    for column, width in widths.items():
        sheet.column_dimensions[column].width = width
    # Pre-number the import rows without formulas so the workbook stays light
    # and opens quickly even when the school fills many rows.
    for row in range(6, TEMPLATE_ROWS + 6):
        serial = sheet.cell(row=row, column=1, value=row - 5)
        serial.font = Font(name="Aptos", size=10, bold=True, color=muted)
        serial.alignment = Alignment(horizontal="center", vertical="center")
        serial.protection = Protection(locked=True)
    for row in range(6, TEMPLATE_ROWS + 6):
        for column in range(1, 8):
            cell = sheet.cell(row=row, column=column)
            cell.border = border
            cell.fill = input_fill if row % 2 else alternate_input_fill
            cell.font = Font(name="Aptos", size=10, color=ink)
            cell.alignment = Alignment(horizontal="center" if column == 1 else "left", vertical="center", wrap_text=column in {2, 3})
            cell.protection = Protection(locked=column == 1)
        sheet.cell(row=row, column=1).value = row - 5
        sheet.cell(row=row, column=1).font = Font(name="Aptos", size=10, bold=True, color=muted)
        sheet.cell(row=row, column=1).alignment = Alignment(horizontal="center", vertical="center")
        sheet.row_dimensions[row].height = 22
    sheet.freeze_panes = "B6"
    sheet.auto_filter.ref = f"A5:G{TEMPLATE_ROWS + 5}"
    sheet.print_title_rows = "1:5"
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.page_setup.orientation = "landscape"
    sheet.conditional_formatting.add(
        f"B6:G{TEMPLATE_ROWS + 5}",
        FormulaRule(
            formula=['AND(COUNTA($B6:$G6)>0,OR($B6="",$C6="",$D6="",$E6="",$F6="",$G6=""))'],
            fill=PatternFill("solid", fgColor="FFF0F0"),
        ),
    )

    lists["A1"] = "Jinsiga"
    lists["A2"] = "Wiil"
    lists["A3"] = "Gabar"
    lists["B1"] = "Level"
    lists["B2"] = SSN_LEVEL_SECONDARY
    lists["B3"] = SSN_LEVEL_MIDDLE
    lists["C1"] = "Dugsi Sare Classes"
    lists["C2"] = SSN_CLASS_FORM4
    lists["D1"] = "Dugsi Dhexe Classes"
    lists["D2"] = SSN_CLASS_GRADE8
    for row in lists.iter_rows(min_row=1, max_row=3, min_col=1, max_col=4):
        for cell in row:
            cell.font = Font(name="Aptos", size=10, bold=cell.row == 1, color=ink)
            cell.border = border
    lists.sheet_state = "hidden"

    def add_name(name, reference):
        defined = DefinedName(name, attr_text=reference)
        try:
            workbook.defined_names.add(defined)
        except AttributeError:
            workbook.defined_names.append(defined)

    add_name("SSNGenderOptions", "'Lists'!$A$2:$A$3")
    add_name("SSNLevelOptions", "'Lists'!$B$2:$B$3")
    add_name("SSNSecondaryClasses", "'Lists'!$C$2:$C$2")
    add_name("SSNMiddleClasses", "'Lists'!$D$2:$D$2")

    gender_validation = DataValidation(type="list", formula1="=SSNGenderOptions", allow_blank=False)
    level_validation = DataValidation(type="list", formula1="=SSNLevelOptions", allow_blank=False)
    class_validation = DataValidation(
        type="list",
        formula1='=INDIRECT(IF($F6="Dugsi Sare","SSNSecondaryClasses","SSNMiddleClasses"))',
        allow_blank=False,
    )
    for validation, title, message in (
        (gender_validation, "Jinsi", "Ka dooro Wiil ama Gabar."),
        (level_validation, "Level", "Ka dooro Dugsi Sare ama Dugsi Dhexe."),
        (class_validation, "Class / Fasalka", "Class-ku wuxuu ku xiran yahay Level-ka."),
    ):
        validation.errorTitle = title
        validation.error = message
        validation.promptTitle = title
        validation.prompt = message
        validation.showErrorMessage = True
        validation.showInputMessage = True
        validation.errorStyle = "stop"
        sheet.add_data_validation(validation)
    gender_validation.add(f"E6:E{TEMPLATE_ROWS + 5}")
    level_validation.add(f"F6:F{TEMPLATE_ROWS + 5}")
    class_validation.add(f"G6:G{TEMPLATE_ROWS + 5}")

    instructions.sheet_view.showGridLines = False
    instructions.column_dimensions["A"].width = 5
    instructions.column_dimensions["B"].width = 30
    instructions.column_dimensions["C"].width = 88
    instructions.merge_cells("B2:C2")
    instructions["B2"] = "SSN · Tilmaamaha Excel-ka"
    instructions["B2"].font = Font(name="Aptos Display", size=18, bold=True, color=white)
    instructions["B2"].fill = title_fill
    instructions["B2"].alignment = Alignment(vertical="center")
    instructions.row_dimensions[2].height = 35
    instruction_rows = [
        (4, "1", "Hal file dugsi kasta", "File-kan waxaa isticmaala hal school account oo keliya. School-ka waxaa system-ku ka qaadanayaa login-ka, sidaas darteed school kale lama dhex gelin karo."),
        (5, "2", "Level iyo Class", "Level ka dooro Dugsi Sare ama Dugsi Dhexe. Class-ka wuxuu si automatic ah ugu xirmayaa Form 4 ama 8aad. Form 4 iyo 8aad ma aha Level."),
        (6, "3", "Magacyada", "4+ iyo 3+ waa ugu yaraan, ma aha tiro go'an. Magacyo ka badan waa la aqbalayaa; ha ku darin magac aan ka muuqan xogta rasmiga ah."),
        (7, "4", "Teleefanka", "Qaabab kala duwan waa la aqbalayaa, sida +252 61..., 25261..., 061... ama 61.... System-ku wuxuu u kaydinayaa qaab nadiif ah."),
        (8, "5", "ID-ga SSN", "ID ha ku qorin Excel-ka. SSN + prefix-ka school-ka + serial-ka guud waxaa si ammaan ah u sameynaya database-ka."),
        (9, "6", "Sawirka ardayga", "Sawirrada Excel-ka laguma darin. Upload-ka kadib waxaad sawir ku dari kartaa arday kasta ama waxaad isticmaali kartaa bulk photo upload."),
        (10, "7", "Kahor upload", "Upload-ku wuxuu akhriyaa tab-ka Ardayda SSN oo keliya. Tab-ka Tusaale waa sharaxaad gooni ah, rows madhanna lama kaydinayo."),
        (11, "8", "Tirada ardayda", "Template-kan wuxuu diyaar u yahay 300 arday; S. No. wuxuu ka bilaabmaa 1 ilaa 300."),
    ]
    for row, number, title, body in instruction_rows:
        instructions.cell(row=row, column=2, value=number).font = Font(name="Aptos", size=11, bold=True, color=teal)
        instructions.cell(row=row, column=3, value=f"{title}: {body}")
        instructions.cell(row=row, column=3).font = Font(name="Aptos", size=10, color=ink)
        instructions.cell(row=row, column=3).alignment = Alignment(wrap_text=True, vertical="top")
        instructions.cell(row=row, column=3).border = border
        instructions.row_dimensions[row].height = 42
    instructions.merge_cells("B13:C13")
    instructions["B13"] = "Xogta rasmiga ah ee ID-ga iyo serial-ka waxaa go'aaminaya SSN system-ka, ma aha Excel row number-ka."
    instructions["B13"].fill = warning_fill
    instructions["B13"].font = Font(name="Aptos", size=10, bold=True, color=ink)
    instructions["B13"].alignment = Alignment(wrap_text=True, vertical="center")
    instructions.row_dimensions[13].height = 32

    examples.sheet_view.showGridLines = False
    examples.sheet_view.zoomScale = 90
    examples.merge_cells("A1:G1")
    examples["A1"] = "SSN · Tusaale xog sax ah"
    examples["A1"].font = Font(name="Aptos Display", size=16, bold=True, color=white)
    examples["A1"].fill = title_fill
    examples.merge_cells("A2:G2")
    examples["A2"] = "Tusaalahan waa reference kaliya; xogta ardayda geli sheet-ka Ardayda SSN."
    examples["A2"].font = Font(name="Aptos", size=10, italic=True, color=muted)
    examples["A2"].alignment = Alignment(wrap_text=True)
    example_headers = headers
    for column, value in enumerate(example_headers, start=1):
        cell = examples.cell(row=4, column=column, value=value)
        cell.font = Font(name="Aptos", size=10, bold=True, color=white)
        cell.fill = header_fill
        cell.border = border
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    example_rows = [
        [1, "Cabdiraxmaan Cabdiraxiim Maxamed Maxamuud", "Aamina Xasan Cabdi", "+252 61 0000000", "Wiil", "Dugsi Sare", "Form 4"],
        [2, "Hodan Maxamed Axmed Cismaan", "Faadumo Cali Daahir", "0610000000", "Gabar", "Dugsi Dhexe", "8aad"],
    ]
    for row_number, values in enumerate(example_rows, start=5):
        for column, value in enumerate(values, start=1):
            cell = examples.cell(row=row_number, column=column, value=value)
            cell.fill = mint_fill if row_number % 2 else soft_fill
            cell.border = border
            cell.font = Font(name="Aptos", size=10, color=ink)
            cell.alignment = Alignment(horizontal="center" if column == 1 else "left", vertical="center", wrap_text=column in {2, 3})
    for column, width in widths.items():
        examples.column_dimensions[column].width = width
    examples.freeze_panes = "A5"
    examples.auto_filter.ref = "A4:G6"

    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return output
