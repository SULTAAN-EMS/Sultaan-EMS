"""Low-memory PNG renderer for the canonical student report card.

The browser print view remains the source of truth for the layout.  This
module mirrors that same sheet server-side for production hosts where a
headless browser is too expensive to start for every image download.
"""

import base64
import io
import textwrap
from pathlib import Path
from urllib.request import Request, urlopen

from flask import current_app
from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps


WIDTH = 764
HEIGHT = 1093
STATIC_COLORS = {
    "navy": "#073986",
    "navy_deep": "#061b58",
    "ink": "#07143b",
    "muted": "#60708d",
    "line": "#d4e2f6",
    "page": "#edf5ff",
    "white": "#ffffff",
}


def _setting(settings, key, fallback=""):
    if hasattr(settings, "get"):
        value = settings.get(key)
    else:
        value = getattr(settings, key, None)
    return value if value not in (None, "") else fallback


def _hex(value, fallback):
    value = str(value or fallback).strip()
    if not value.startswith("#") or len(value) not in (4, 7):
        return fallback
    if len(value) == 4:
        value = "#" + "".join(ch * 2 for ch in value[1:])
    return value


def _font(size, bold=False, arabic=False):
    font_root = Path(current_app.static_folder) / "fonts"
    if arabic:
        name = "NotoSansArabic-Bold.ttf" if bold else "NotoSansArabic-Regular.ttf"
    else:
        name = "Inter-Bold.ttf" if bold else "Inter-Regular.ttf"
    path = font_root / name
    try:
        return ImageFont.truetype(str(path), max(8, int(size)))
    except OSError:
        return ImageFont.load_default()


def _has_arabic(value):
    return any("\u0600" <= char <= "\u06ff" for char in str(value or ""))


def _shape_text(value):
    value = str(value or "")
    if not _has_arabic(value):
        return value
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
        return get_display(arabic_reshaper.reshape(value))
    except ImportError:
        return value


def _text_size(draw, value, font):
    box = draw.textbbox((0, 0), value, font=font)
    return box[2] - box[0], box[3] - box[1]


def _fit(draw, value, font, max_width):
    value = _shape_text(value)
    if _text_size(draw, value, font)[0] <= max_width:
        return value
    ellipsis = "..."
    while value and _text_size(draw, value + ellipsis, font)[0] > max_width:
        value = value[:-1]
    return value.rstrip() + ellipsis


def _text(draw, xy, value, font, fill, max_width=None, anchor=None):
    value = _shape_text(value)
    if max_width is not None:
        value = _fit(draw, value, font, max_width)
    draw.text(xy, value, font=font, fill=fill, anchor=anchor)
    return value


def _gradient(size, first, second, radius=0):
    width, height = size
    image = Image.new("RGB", size)
    pixels = image.load()
    first_rgb = ImageColor.getrgb(first)
    second_rgb = ImageColor.getrgb(second)
    for y in range(height):
        ratio = y / max(1, height - 1)
        color = tuple(int(first_rgb[index] * (1 - ratio) + second_rgb[index] * ratio) for index in range(3))
        for x in range(width):
            pixels[x, y] = color
    if radius:
        mask = Image.new("L", size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, width - 1, height - 1), radius=radius, fill=255)
        image.putalpha(mask)
    return image


def _paste_gradient(canvas, box, first, second, radius):
    left, top, right, bottom = box
    gradient = _gradient((right - left, bottom - top), first, second, radius)
    canvas.paste(gradient, (left, top), gradient if gradient.mode == "RGBA" else None)


def _source_bytes(source):
    value = str(source or "").strip()
    if not value:
        return None
    if value.startswith("data:") and "," in value:
        header, encoded = value.split(",", 1)
        if ";base64" in header.lower():
            return base64.b64decode(encoded)
        return encoded.encode("utf-8")
    if value.startswith(("http://", "https://")):
        try:
            request = Request(value, headers={"User-Agent": "SULTAAN-EMS report renderer"})
            with urlopen(request, timeout=6) as response:
                return response.read(10 * 1024 * 1024 + 1)
        except (OSError, TimeoutError):
            return None
    normalized = value.replace("\\", "/")
    static_root = Path(current_app.static_folder).resolve()
    if normalized.startswith("/static/"):
        path = (static_root / normalized[len("/static/"):]).resolve()
    elif normalized.startswith("static/"):
        path = (static_root / normalized[len("static/"):]).resolve()
    else:
        path = Path(normalized)
        if not path.is_absolute():
            path = (static_root / normalized.lstrip("/")).resolve()
    if static_root not in path.parents and path != static_root:
        return None
    try:
        return path.read_bytes() if path.is_file() else None
    except OSError:
        return None


def _load_image(source, size=None, contain=False):
    data = _source_bytes(source)
    if not data:
        return None
    try:
        image = Image.open(io.BytesIO(data)).convert("RGBA")
    except (OSError, ValueError):
        return None
    if size:
        if contain:
            image.thumbnail(size, Image.Resampling.LANCZOS)
            result = Image.new("RGBA", size, (255, 255, 255, 0))
            result.alpha_composite(image, ((size[0] - image.width) // 2, (size[1] - image.height) // 2))
            return result
        image = ImageOps.fit(image, size, method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    return image


def _draw_icon(draw, x, y, size, kind, color="#ffffff"):
    """Draw small print-safe line icons without depending on Font Awesome."""
    cx, cy = x + size / 2, y + size / 2
    stroke = max(2, size // 13)
    if kind == "user":
        draw.ellipse((cx - size * .13, cy - size * .28, cx + size * .13, cy - size * .02), fill=color)
        draw.arc((cx - size * .32, cy - size * .04, cx + size * .32, cy + size * .45), 180, 360, fill=color, width=stroke)
    elif kind == "calendar":
        draw.rounded_rectangle((x + size * .18, y + size * .2, x + size * .82, y + size * .82), radius=3, outline=color, width=stroke)
        draw.line((x + size * .18, y + size * .38, x + size * .82, y + size * .38), fill=color, width=stroke)
        draw.line((x + size * .35, y + size * .1, x + size * .35, y + size * .29), fill=color, width=stroke)
        draw.line((x + size * .65, y + size * .1, x + size * .65, y + size * .29), fill=color, width=stroke)
    elif kind == "id":
        draw.rounded_rectangle((x + size * .12, y + size * .23, x + size * .88, y + size * .77), radius=3, outline=color, width=stroke)
        draw.ellipse((x + size * .22, y + size * .37, x + size * .37, y + size * .54), outline=color, width=stroke)
        draw.line((x + size * .47, y + size * .4, x + size * .77, y + size * .4), fill=color, width=stroke)
        draw.line((x + size * .47, y + size * .56, x + size * .7, y + size * .56), fill=color, width=stroke)
    elif kind == "cap":
        draw.polygon([(cx, y + size * .16), (x + size * .84, cy - size * .06), (cx, y + size * .34), (x + size * .16, cy - size * .06)], outline=color, fill=None)
        draw.line((cx, y + size * .34, cx, y + size * .68), fill=color, width=stroke)
        draw.arc((x + size * .32, y + size * .3, x + size * .68, y + size * .72), 0, 180, fill=color, width=stroke)
    elif kind == "clip":
        draw.rounded_rectangle((x + size * .2, y + size * .12, x + size * .8, y + size * .86), radius=2, outline=color, width=stroke)
        for offset in (.32, .47, .62):
            draw.line((x + size * .32, y + size * offset, x + size * .68, y + size * offset), fill=color, width=stroke)
    else:
        draw.ellipse((x + size * .22, y + size * .22, x + size * .78, y + size * .78), outline=color, width=stroke)


def _badge(canvas, draw, box, label, fill, text_color="#ffffff", font_size=12):
    draw.rounded_rectangle(box, radius=box[3] - box[1], fill=fill)
    _text(draw, ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), label, _font(font_size, True, _has_arabic(label)), text_color, max_width=box[2] - box[0] - 10, anchor="mm")


def _draw_label_value(draw, x, y, width, label, value, icon, line_color="#ccd9ec"):
    draw.line((x, y + 40, x + width, y + 40), fill=line_color, width=1)
    draw.rounded_rectangle((x, y + 8, x + 29, y + 37), radius=15, fill=STATIC_COLORS["navy"])
    _draw_icon(draw, x + 5, y + 13, 19, icon)
    _text(draw, (x + 39, y + 7), label.upper(), _font(8, True), "#071f58", max_width=width - 39)
    _text(draw, (x + 39, y + 22), value or "-", _font(11, True, _has_arabic(value)), STATIC_COLORS["ink"], max_width=width - 39)


def _number(value):
    if value is None:
        return "-"
    try:
        number = float(value)
        return str(int(number)) if number.is_integer() else f"{number:.2f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return str(value)


def _rows(payload):
    result = []
    for row in payload.get("subjects", []) or []:
        grade = row.get("grade") or {}
        if row.get("is_missing"):
            score, grade_text, remark = "--", "--", "--"
        elif row.get("is_uf"):
            score, grade_text, remark = "MG", "MG", "--"
        else:
            score = _number(row.get("score"))
            grade_text = grade.get("grade") if grade.get("grade") != "NOT CONFIGURED" else "-"
            remark = grade.get("comment") or "-"
        result.append((row.get("subject") or "Maaddo", _number(row.get("max_score")), score, grade_text or "-", remark, grade))
    for behavior in payload.get("behavior_reports", []) or []:
        sessions = behavior.get("current_sessions") or []
        session = sessions[0] if sessions else {}
        final_score = session.get("final_score")
        grade = behavior.get("grade") or {}
        result.append((behavior.get("subject_name") or "Hab-dhaqan", _number(session.get("maximum_score")) if session else "-", _number(final_score) if final_score is not None else "--", grade.get("grade") or "-", grade.get("description") or "-", grade))
    return result


def render_report_card_png(payload, student, exam, settings, result_scope, student_photo_url=""):
    """Return a 764x1093 PNG matching the print report's visual hierarchy."""
    primary = _hex(_setting(settings, "print_layout_banner_color", "#073986"), "#073986")
    accent = _hex(_setting(settings, "print_layout_banner_accent", "#22d3ee"), "#22d3ee")
    header = _hex(_setting(settings, "print_layout_header_color", "#08266e"), "#08266e")
    border = _hex(_setting(settings, "print_layout_border_color", "#d4e2f6"), "#d4e2f6")
    text_color = _hex(_setting(settings, "print_layout_text_color", "#07143b"), "#07143b")
    canvas = Image.new("RGB", (WIDTH, HEIGHT), STATIC_COLORS["page"])
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((4, 4, WIDTH - 5, HEIGHT - 5), radius=11, fill="#ffffff", outline=border, width=2)

    logo = _load_image(_setting(settings, "logo_path"), (68, 68), contain=True)
    if logo:
        canvas.paste(logo, (20, 15), logo)
    else:
        draw.ellipse((20, 15, 88, 83), fill="#ffffff", outline=border, width=2)
        _draw_icon(draw, 34, 29, 40, "cap", primary)
    school_name = _setting(settings, "school_name", "TAYSIIR INTERNATIONAL SCHOOLS")
    _text(draw, (99, 22), school_name, _font(25, True, _has_arabic(school_name)), header, max_width=490)
    _text(draw, (99, 51), _setting(settings, "school_motto", "EXCELLENCE THROUGH KNOWLEDGE"), _font(12, True), accent, max_width=480)
    _text(draw, (99, 68), _setting(settings, "print_subtitle", "OFFICIAL ACADEMIC REPORT"), _font(9, True), "#60708d", max_width=480)

    _paste_gradient(canvas, (625, 18, 744, 62), primary, "#05205f", 23)
    draw = ImageDraw.Draw(canvas)
    year_name = getattr(getattr(exam, "academic_year", None), "name", None) or result_scope.get("academic_year_name", "")
    _text(draw, (684, 40), year_name, _font(16, True), "#ffffff", max_width=106, anchor="mm")

    _paste_gradient(canvas, (14, 89, 750, 128), primary, accent, 12)
    draw = ImageDraw.Draw(canvas)
    draw.line((113, 108, 194, 108), fill="#b9e6f5", width=1)
    draw.line((568, 108, 649, 108), fill="#b9e6f5", width=1)
    exam_name = getattr(exam, "name", None) or "FINAL EXAMINATION"
    _text(draw, (381, 108), f"{exam_name.upper()} RESULT", _font(16, True), "#ffffff", max_width=365, anchor="mm")

    # Student information section.
    draw.rounded_rectangle((14, 137, 750, 331), radius=12, fill="#ffffff", outline=border, width=2)
    draw.rounded_rectangle((30, 137, 184, 170), radius=0, fill=primary)
    _draw_icon(draw, 42, 143, 18, "user")
    _text(draw, (63, 153), _setting(settings, "print_student_heading", "XOGTA ARDEYGA"), _font(12, True), "#ffffff", max_width=112, anchor="lm")
    photo = _load_image(student_photo_url, (112, 122))
    if photo:
        mask = Image.new("L", photo.size, 0)
        ImageDraw.Draw(mask).ellipse((0, 0, photo.width - 1, photo.height - 1), fill=255)
        canvas.paste(photo, (30, 182), mask)
    else:
        draw.ellipse((30, 182, 142, 304), fill="#5f9ee8")
        _draw_icon(draw, 57, 214, 58, "user")

    info_x, info_w = 164, 438
    name = getattr(student, "full_name", "")
    mother = getattr(student, "mother_name", "")
    code = getattr(student, "student_code", "")
    level_name = result_scope.get("level_name", "")
    class_name = result_scope.get("class_name", "")
    _draw_label_value(draw, info_x, 181, info_w, "Magaca Ardeyga", name, "user")
    _draw_label_value(draw, info_x, 224, 205, "Magaca Hooyada", mother, "user")
    _draw_label_value(draw, 380, 224, 222, "Tirataxaane (ID)", code, "id")
    _draw_label_value(draw, info_x, 267, 205, "Heerka / Fasalka", f"{level_name} / {class_name}", "cap")
    _draw_label_value(draw, 380, 267, 222, "Download Date", "", "calendar")

    qr = _load_image((payload.get("verification") or {}).get("qr_code"), (102, 102), contain=True)
    draw.rounded_rectangle((632, 180, 735, 307), radius=12, fill="#ffffff", outline="#8aa6d0", width=2)
    if qr:
        canvas.paste(qr, (632, 183), qr)
    else:
        _draw_icon(draw, 662, 210, 42, "id", text_color)
    draw.rectangle((632, 281, 735, 307), fill=primary)
    _text(draw, (684, 294), "HALAKAN KA XAQIIJI", _font(8, True), "#ffffff", max_width=97, anchor="mm")

    # Marks section. The box intentionally expands like the print CSS grid so
    # short reports keep the same balanced white space as the print sheet.
    rows = _rows(payload)
    marks_top, marks_bottom = 340, 862
    draw.rounded_rectangle((14, marks_top, 750, marks_bottom), radius=12, fill="#ffffff", outline=border, width=2)
    draw.rectangle((14, marks_top, 750, marks_top + 34), fill=primary)
    _draw_icon(draw, 29, marks_top + 8, 17, "clip")
    _text(draw, (57, marks_top + 17), _setting(settings, "print_marks_heading", "NATIIJADA IMTIXAANKA"), _font(12, True), "#ffffff", max_width=660, anchor="lm")
    table_y = marks_top + 34
    columns = [14, 47, 330, 435, 526, 611, 750]
    headers = ["No.", "Maado", "Full Marks", "Marks Obtained", "Grade", "Remarks"]
    for index in range(6):
        draw.rectangle((columns[index], table_y, columns[index + 1], table_y + 35), fill="#f8fbff", outline="#dbe5f3")
        _text(draw, ((columns[index] + columns[index + 1]) / 2, table_y + 18), headers[index], _font(8, True), "#071f58", max_width=columns[index + 1] - columns[index] - 6, anchor="mm")
    row_height = 37
    for index, (subject, maximum, score, grade_text, remark, grade) in enumerate(rows, 1):
        top = table_y + 35 + (index - 1) * row_height
        bottom = top + row_height
        if bottom > marks_bottom - 3:
            break
        for column in range(6):
            draw.rectangle((columns[column], top, columns[column + 1], bottom), fill="#ffffff" if index % 2 else "#fbfdff", outline="#dbe5f3")
        _text(draw, ((columns[0] + columns[1]) / 2, top + row_height / 2), str(index), _font(9, True), text_color, anchor="mm")
        _text(draw, (columns[1] + 8, top + row_height / 2), subject.upper(), _font(10, True, _has_arabic(subject)), text_color, max_width=columns[2] - columns[1] - 16, anchor="lm")
        _text(draw, ((columns[2] + columns[3]) / 2, top + row_height / 2), maximum, _font(9, True), text_color, anchor="mm")
        score_fill = "#fce8e8" if score in {"0", "--"} else "#edf3fa"
        score_text = "#a52323" if score == "0" else "#60708d"
        draw.rounded_rectangle((columns[3] + 10, top + 7, columns[4] - 10, bottom - 7), radius=12, fill=score_fill, outline="#c9d7e6", width=1)
        _text(draw, ((columns[3] + columns[4]) / 2, top + row_height / 2), score, _font(10, True), score_text, anchor="mm")
        _badge(canvas, draw, (columns[4] + 14, top + 7, columns[5] - 14, bottom - 7), grade_text, "#f2f6fa", "#60708d", 9)
        _text(draw, (columns[5] + 8, top + row_height / 2), remark, _font(9, True, _has_arabic(remark)), "#0047c2", max_width=columns[6] - columns[5] - 16, anchor="lm")

    # Summary cards.
    summary_y = 878
    summary_h = 64
    summary_labels = [("Total Marks", _number(payload.get("max_total")), "Out of " + _number(payload.get("max_total"))), ("Marks Obtained", _number(payload.get("total")), "Out of " + _number(payload.get("max_total"))), ("Percentage", _number(payload.get("average")) + "%", ""), ("Grade", (payload.get("overall_grade") or {}).get("grade") or "-", (payload.get("overall_grade") or {}).get("comment") or ""), ("Rank", f"{payload.get('rank')}aad" if payload.get("rank") else "-", "In Class")]
    card_gap = 7
    card_w = (736 - card_gap * 4) // 5
    for index, (label, value, note) in enumerate(summary_labels):
        left = 14 + index * (card_w + card_gap)
        draw.rounded_rectangle((left, summary_y, left + card_w, summary_y + summary_h), radius=10, fill="#ffffff", outline=border, width=2)
        draw.ellipse((left + 8, summary_y + 19, left + 27, summary_y + 38), fill="#eaf2ff")
        _text(draw, (left + 35, summary_y + 13), label.upper(), _font(7, True), "#071f58", max_width=card_w - 40)
        _text(draw, (left + 35, summary_y + 29), value, _font(13, True, _has_arabic(value)), text_color, max_width=card_w - 40)
        if note:
            _text(draw, (left + 35, summary_y + 47), note, _font(6, True), "#60708d", max_width=card_w - 40)

    # Footer/comment and signature band.
    bottom_y = 956
    draw.rounded_rectangle((14, bottom_y, 434, 1068), radius=10, fill="#ffffff", outline=border, width=2)
    _text(draw, (29, bottom_y + 14), _setting(settings, "print_comments_heading", "COMMENTS"), _font(10, True), header, max_width=180)
    comment = payload.get("comment") or ""
    wrapped = textwrap.wrap(str(comment), width=48)[:3]
    for offset, line in enumerate(wrapped):
        _text(draw, (29, bottom_y + 42 + offset * 17), line, _font(9, False, _has_arabic(line)), "#425b79", max_width=380)
    draw.line((465, bottom_y + 68, 598, bottom_y + 68), fill=primary, width=2)
    _text(draw, (532, bottom_y + 33), "Signature", _font(14, True), header, anchor="mm")
    _text(draw, (532, bottom_y + 86), _setting(settings, "print_signature_title", "MAAMULKA DUGSIGA"), _font(8, True), text_color, max_width=130, anchor="mm")
    _text(draw, (532, bottom_y + 101), _setting(settings, "print_signature_subtitle", "SCHOOL ADMINISTRATION"), _font(7, True), text_color, max_width=130, anchor="mm")
    stamp = _load_image(_setting(settings, "school_stamp_path"), (80, 80), contain=True)
    if stamp:
        canvas.paste(stamp, (650, bottom_y + 16), stamp)
    else:
        draw.ellipse((651, bottom_y + 13, 730, bottom_y + 92), outline=primary, width=2)
        _text(draw, (690, bottom_y + 53), "TIS", _font(22, True), primary, anchor="mm")
    return _png_bytes(canvas)


def _png_bytes(image):
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()
