import io
import unittest
from pathlib import Path

from flask import Flask
from openpyxl import load_workbook
from werkzeug.datastructures import FileStorage

from app.ssn_import import create_ssn_candidate_template, parse_candidate_file
from app.routes_ssn_exam import _template_download_filename, _template_download_headers


class SsnExcelTemplateTests(unittest.TestCase):
    def test_school_template_download_uses_school_scoped_filename_and_no_store(self):
        filename = _template_download_filename(
            school_name="Dugsiga SOS",
            extension="xlsx",
        )
        headers = _template_download_headers(filename=filename)

        self.assertEqual(filename, "SSN - Dugsiga SOS - Diiwaanka Ardeyda.xlsx")
        self.assertEqual(headers["Content-Disposition"], f'attachment; filename="{filename}"')
        self.assertEqual(headers["Cache-Control"], "private, no-store, max-age=0")
        self.assertEqual(headers["Vary"], "Cookie")

    def test_template_has_premium_sheets_and_dropdown_contract(self):
        payload = create_ssn_candidate_template().getvalue()
        workbook = load_workbook(io.BytesIO(payload))

        self.assertEqual(
            workbook.sheetnames,
            ["Ardayda SSN", "Tilmaamaha", "Tusaale", "Lists"],
        )
        sheet = workbook["Ardayda SSN"]
        self.assertEqual(sheet.freeze_panes, "B6")
        self.assertEqual(sheet["A5"].value, "S. No.")
        self.assertEqual(sheet["B5"].value, "Magaca Ardayga")
        self.assertEqual(sheet["F5"].value, "Level")
        self.assertEqual(sheet["G5"].value, "Class / Fasalka")
        self.assertEqual(len(sheet.data_validations.dataValidation), 3)
        self.assertEqual(sheet.auto_filter.ref, "A5:G305")
        self.assertEqual(sheet["A6"].value, 1)
        self.assertEqual(sheet["A305"].value, 300)
        self.assertEqual(workbook["Lists"].sheet_state, "hidden")

    def test_template_rows_parse_with_separate_level_and_class(self):
        workbook = load_workbook(
            io.BytesIO(create_ssn_candidate_template().getvalue())
        )
        sheet = workbook["Ardayda SSN"]
        sheet["B6"] = "cabdiraxmaan cabdiraxiim maxamed maxamuud"
        sheet["C6"] = "aamina xasan cabdi"
        sheet["D6"] = "0610000000"
        sheet["E6"] = "Wiil"
        sheet["F6"] = "Dugsi Sare"
        sheet["G6"] = "Form 4"

        output = io.BytesIO()
        workbook.save(output)
        output.seek(0)
        result = parse_candidate_file(
            FileStorage(stream=output, filename="ssn-students.xlsx"),
            require_mother_name=True,
            require_phone=True,
        )

        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.rows), 1)
        self.assertEqual(result.rows[0]["full_name"], "Cabdiraxmaan Cabdiraxiim Maxamed Maxamuud")
        self.assertEqual(result.rows[0]["level_label"], "Dugsi Sare")
        self.assertEqual(result.rows[0]["class_label"], "Form 4")
        self.assertEqual(result.rows[0]["phone"], "+252 61 0000000")

    def test_same_file_gets_a_stable_content_hash(self):
        payload = create_ssn_candidate_template().getvalue()

        first = parse_candidate_file(
            FileStorage(stream=io.BytesIO(payload), filename="ssn-students.xlsx"),
            require_mother_name=True,
            require_phone=True,
        )
        second = parse_candidate_file(
            FileStorage(stream=io.BytesIO(payload), filename="renamed-copy.xlsx"),
            require_mother_name=True,
            require_phone=True,
        )

        self.assertTrue(first.content_hash)
        self.assertEqual(first.content_hash, second.content_hash)

    def test_serial_numbers_do_not_turn_blank_rows_into_candidates(self):
        output = io.BytesIO(create_ssn_candidate_template().getvalue())
        result = parse_candidate_file(
            FileStorage(stream=output, filename="ssn-students.xlsx"),
            require_mother_name=True,
            require_phone=True,
        )

        self.assertEqual(result.rows, [])
        self.assertTrue(any("rows arday" in error for error in result.errors))

    def test_template_embeds_organization_logo_and_school_identity(self):
        app = Flask(
            __name__,
            static_folder=str(Path(__file__).resolve().parent / "app" / "static"),
        )
        with app.app_context():
            payload = create_ssn_candidate_template(
                organization_name="Somalia Schools Network",
                organization_logo_path="/images/sultaan-ems-owner-logo-sample.jpg",
                school_name="Dugsiga SOS",
                exam_title="Imtixaanka Dhexe ee SSN",
            ).getvalue()

        workbook = load_workbook(io.BytesIO(payload))
        sheet = workbook["Ardayda SSN"]
        self.assertIn("SOMALIA SCHOOLS NETWORK", sheet["B1"].value)
        self.assertIn("Dugsiga SOS", sheet["A3"].value)
        self.assertEqual(len(sheet._images), 1)

    def test_mismatched_level_and_class_is_rejected(self):
        workbook = load_workbook(
            io.BytesIO(create_ssn_candidate_template().getvalue())
        )
        sheet = workbook["Ardayda SSN"]
        sheet["B6"] = "Cabdiraxmaan Cabdiraxiim Maxamed Maxamuud"
        sheet["C6"] = "Aamina Xasan Cabdi"
        sheet["D6"] = "0610000000"
        sheet["E6"] = "Wiil"
        sheet["F6"] = "Dugsi Sare"
        sheet["G6"] = "8aad"

        output = io.BytesIO()
        workbook.save(output)
        output.seek(0)
        result = parse_candidate_file(
            FileStorage(stream=output, filename="ssn-students.xlsx"),
            require_mother_name=True,
            require_phone=True,
        )

        self.assertEqual(result.rows, [])
        self.assertTrue(any("Heerka iyo fasalku ma waafaqaan" in error for error in result.errors))


if __name__ == "__main__":
    unittest.main()
