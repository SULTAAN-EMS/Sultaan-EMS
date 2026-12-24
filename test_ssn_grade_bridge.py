import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from app.ssn_exam_service import ssn_grade_details, ssn_parse_score_input, ssn_rescale_score, ssn_score_for_core, ssn_subject_max_score


class SsnGradeBridgeTests(unittest.TestCase):
    def test_ssn_subject_uses_the_linked_grade_management_full_mark(self):
        subject = SimpleNamespace(id=7, max_score=Decimal("100"))
        configuration = SimpleNamespace(default_full_marks=Decimal("10"))
        with patch("app.ssn_exam_service.ssn_marking_configuration", return_value=configuration):
            self.assertEqual(
                ssn_subject_max_score(1, subject, "Dugsi Sare"),
                Decimal("10"),
            )

    def test_ssn_subject_falls_back_without_a_level_configuration(self):
        subject = SimpleNamespace(id=7, max_score=Decimal("100"))
        with patch("app.ssn_exam_service.ssn_marking_configuration", return_value=None):
            self.assertEqual(
                ssn_subject_max_score(1, subject, "Dugsi Dhexe"),
                Decimal("100"),
            )

    def test_ssn_grade_normalizes_old_and_new_maximums_to_one_scale(self):
        payload = {
            "grade": "B",
            "grade_point": 3.2,
            "is_pass": True,
            "comment": "Good",
            "badge_color": "#1d4ed8",
            "text_color": "#fff",
            "background_color": "#dbeafe",
            "border_color": "#93c5fd",
            "comment_color": "#1e3a8a",
        }
        cache = {
            "exam": [{
                "min_score": Decimal("75"),
                "max_score": Decimal("90"),
                "payload": payload,
            }],
            "global": [],
            "fallback": [],
        }
        configuration = SimpleNamespace(default_full_marks=Decimal("10"))
        with patch("app.ssn_exam_service.ssn_core_exam_id", return_value=4), \
             patch("app.ssn_exam_service.ssn_marking_configuration", return_value=configuration), \
             patch("app.services.load_grade_scale_cache", return_value=cache):
            old_snapshot = ssn_grade_details(1, Decimal("88"), Decimal("100"), "Dugsi Sare")
            new_entry = ssn_grade_details(1, Decimal("8.8"), Decimal("10"), "Dugsi Sare")

        self.assertEqual(old_snapshot["percentage"], 88.0)
        self.assertEqual(new_entry["percentage"], 88.0)
        self.assertEqual(old_snapshot["grade"]["grade"], "B")
        self.assertEqual(new_entry["grade"]["grade"], "B")

    def test_published_core_score_uses_core_maximum(self):
        self.assertEqual(ssn_score_for_core(Decimal("88"), Decimal("100"), Decimal("10")), Decimal("8.80"))
        self.assertEqual(ssn_score_for_core(Decimal("8.8"), Decimal("10"), Decimal("10")), Decimal("8.80"))

    def test_score_input_supports_two_decimal_keypad_shortcut_and_bounds(self):
        score, error = ssn_parse_score_input("4567", Decimal("100"))
        self.assertEqual(score, Decimal("45.67"))
        self.assertIsNone(error)

        score, error = ssn_parse_score_input("898", Decimal("10"))
        self.assertEqual(score, Decimal("8.98"))
        self.assertIsNone(error)

        score, error = ssn_parse_score_input("100", Decimal("100"))
        self.assertEqual(score, Decimal("100.00"))
        self.assertIsNone(error)

        score, error = ssn_parse_score_input("101", Decimal("100"))
        self.assertIsNone(score)
        self.assertEqual(error, "over_max")

        score, error = ssn_parse_score_input("100", Decimal("10"))
        self.assertIsNone(score)
        self.assertEqual(error, "over_max")

        score, error = ssn_parse_score_input("1000", Decimal("100"))
        self.assertIsNone(score)
        self.assertEqual(error, "over_max")

        score, error = ssn_parse_score_input("100000", Decimal("100"))
        self.assertIsNone(score)
        self.assertEqual(error, "over_max")

    def test_old_result_snapshot_is_rescaled_to_live_maximum(self):
        self.assertEqual(
            ssn_rescale_score(Decimal("88"), Decimal("100"), Decimal("10")),
            Decimal("8.80"),
        )


if __name__ == "__main__":
    unittest.main()
