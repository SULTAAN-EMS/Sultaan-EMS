import unittest

from app.ssn_import import MAX_SCHOOLS_PER_EXAM, validate_candidate_fields


class SsnPhase2PolicyTests(unittest.TestCase):
    def test_exam_school_memberships_are_unlimited(self):
        self.assertIsNone(MAX_SCHOOLS_PER_EXAM)

    def test_form_four_is_canonicalised(self):
        row, errors = validate_candidate_fields(
            full_name="Candidate One Example Student",
            external_reference="SOS-0001",
            level_label="Dugsi Sare",
            class_label="Form 4",
        )
        self.assertEqual(errors, [])
        self.assertEqual(row["level_label"], "Dugsi Sare")
        self.assertEqual(row["class_label"], "Form 4")

    def test_grade_eight_is_canonicalised(self):
        row, errors = validate_candidate_fields(
            full_name="Candidate Two Example Student",
            external_reference="SOS-0002",
            level_label="Dugsi Dhexe",
            class_label="Grade 8",
        )
        self.assertEqual(errors, [])
        self.assertEqual(row["level_label"], "Dugsi Dhexe")
        self.assertEqual(row["class_label"], "8aad")

    def test_non_certifying_level_is_rejected(self):
        _row, errors = validate_candidate_fields(
            full_name="Candidate Three Example Student",
            external_reference="SOS-0003",
            level_label="Dugsi Hoose",
            class_label="Grade 5 A",
        )
        self.assertTrue(any(error.startswith("Heerka iyo fasalku ma waafaqaan") for error in errors))

    def test_name_is_normalised_and_requires_four_parts(self):
        row, errors = validate_candidate_fields(
            full_name="mAxamed Cabdi xAsan cali",
            external_reference="SOS-0004",
            level_label="Dugsi Sare",
            class_label="Form 4",
        )
        self.assertEqual(errors, [])
        self.assertEqual(row["full_name"], "Maxamed Cabdi Xasan Cali")

    def test_name_with_three_parts_is_rejected(self):
        _row, errors = validate_candidate_fields(
            full_name="Maxamed Cabdi Xasan",
            external_reference="SOS-0005",
            level_label="Dugsi Sare",
            class_label="Form 4",
        )
        self.assertIn("magaca waa inuu ka koobnaadaa ugu yaraan 4 magac", errors)

    def test_name_with_more_than_four_parts_is_allowed(self):
        row, errors = validate_candidate_fields(
            full_name="Maxamed Cabdi Xasan Cali Nuur",
            external_reference="SOS-0006",
            level_label="Dugsi Sare",
            class_label="Form 4",
        )
        self.assertEqual(errors, [])
        self.assertEqual(row["full_name"], "Maxamed Cabdi Xasan Cali Nuur")

    def test_section_labels_are_rejected(self):
        _row, errors = validate_candidate_fields(
            full_name="Maxamed Cabdi Xasan Cali",
            external_reference="SOS-0007",
            level_label="Dugsi Sare",
            class_label="Form 4 A",
        )
        self.assertTrue(any("Heerka iyo fasalku ma waafaqaan" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
