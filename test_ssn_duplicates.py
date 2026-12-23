"""Regression coverage for SSN duplicate suggestions."""

from types import SimpleNamespace
import unittest

from app.ssn_duplicates import find_candidate_duplicate_groups


def candidate(
    candidate_id,
    name,
    mother,
    phone,
    school_id=1,
    school_name="Dugsiga SOS",
    gender="Male",
    level="Dugsi Sare",
    class_label="Form 4",
):
    school = SimpleNamespace(name=school_name)
    exam_school = SimpleNamespace(school=school)
    return SimpleNamespace(
        id=candidate_id,
        exam_school_id=school_id,
        school_id=school_id,
        exam_school=exam_school,
        full_name_snapshot=name,
        mother_name_snapshot=mother,
        phone_snapshot=phone,
        gender_snapshot=gender,
        level_label=level,
        class_label=class_label,
        school_student_id=f"SSN-SOS-{candidate_id:04d}",
        candidate_code=f"SSN-CODE{candidate_id}",
        photo_path_snapshot=None,
        status="active",
    )


class SsnDuplicateDetectionTests(unittest.TestCase):
    def test_exact_same_school_rows_are_marked_as_real_duplicate(self):
        groups = find_candidate_duplicate_groups([
            candidate(1, "Nuur Axmed Maxamed Naaleeye", "Maryama Axmed Cismaan", "+252 61 7009900"),
            candidate(2, "Nuur Axmed Maxamed Naaleeye", "Maryama Axmed Cismaan", "0617009900"),
        ])

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["kind"], "exact")
        self.assertEqual(groups[0]["score"], 100)

    def test_changed_phone_or_class_still_flags_same_identity(self):
        groups = find_candidate_duplicate_groups([
            candidate(1, "Cabdiraxmaan Cabdiraxiim Maxamed Maxamuud", "Aamina Xasan Cabdi", "+252 61 7009900"),
            candidate(2, "Cabdiraxmaan Cabdiraxiim Maxamed Maxamuud", "Aamina Xasan Cabdi", "+252 61 8009900", class_label="8aad", level="Dugsi Dhexe"),
        ])

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["kind"], "exact")
        self.assertEqual(groups[0]["score"], 96)

    def test_cross_school_match_is_only_a_review_suggestion(self):
        groups = find_candidate_duplicate_groups([
            candidate(1, "Caa'isha Ibraahiim Salaad Daahir", "Sundus Xuseen Daahir", "+252 61 7009900", gender="Female"),
            candidate(2, "Caa'isha Ibraahim Salaad Daahir", "Sundus Xuseen Daahir", "+252 61 8009900", school_id=2, school_name="Dugsiga Moonlight", gender="Female"),
        ])

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["kind"], "suspicious")
        self.assertLess(groups[0]["score"], 90)

    def test_unrelated_candidates_are_not_flagged(self):
        groups = find_candidate_duplicate_groups([
            candidate(1, "Cabdiraxmaan Maxamed Cali", "Aamina Xasan Cabdi", "+252 61 7009900"),
            candidate(2, "Maryama Axmed Nuur", "Faadumo Maxamed Cali", "+252 61 8009900", gender="Female"),
        ])

        self.assertEqual(groups, [])


if __name__ == "__main__":
    unittest.main()
