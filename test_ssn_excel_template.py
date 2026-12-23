import io
import unittest
from pathlib import Path

from flask import Flask
from openpyxl import load_workbook
from werkzeug.datastructures import FileStorage

from app.ssn_import import create_ssn_candidate_template, parse_candidate_file


class SsnExcelTemplateTests(unittest.TestCase):
    def test_template_has_premium_sheets_and_dropdown_contract(self):
        payload = create_ssn_candidate_template().getvalue()
        workbook = load_workbook(io.BytesIO(payload))

        self.assertEqual(
            workbook.sheetnames,
            ["Ardayda SSN", "Tilmaamaha", "Tusaale", "Lists"],
        )
        sheet = workbook["Ardayda SSN"]
        self.assertEqual(sheet.freeze_panes, "A6")
        self.assertEqual(sheet["E5"].value, "Level")
        self.assertEqual(sheet["F5"].value, "Class / Fasalka")
        self.assertIsNone(sheet["G5"].value)
        self.assertEqual(len(sheet.data_validations.dataValidation), 3)
        self.assertEqual(sheet.auto_filter.ref, "A5:F2005")
        self.assertEqual(workbook["Lists"].sheet_state, "hidden")

    def test_template_rows_parse_with_separate_level_and_class(self):
        workbook = load_workbook(
            io.BytesIO(create_ssn_candidate_template().getvalue())
        )
        sheet = workbook["Ardayda SSN"]
        sheet["A6"] = "cabdiraxmaan cabdiraxiim maxamed maxamuud"
        sheet["B6"] = "aamina xasan cabdi"
        sheet["C6"] = "0610000000"
        sheet["D6"] = "Wiil"
        sheet["E6"] = "Dugsi Sare"
        sheet["F6"] = "Form 4"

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
        sheet["A6"] = "Cabdiraxmaan Cabdiraxiim Maxamed Maxamuud"
        sheet["B6"] = "Aamina Xasan Cabdi"
        sheet["C6"] = "0610000000"
        sheet["D6"] = "Wiil"
        sheet["E6"] = "Dugsi Sare"
        sheet["F6"] = "8aad"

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
