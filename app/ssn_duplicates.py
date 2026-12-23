"""Conservative duplicate detection for the isolated SSN candidate registry."""

from collections import defaultdict
from difflib import SequenceMatcher
from itertools import combinations
import unicodedata

from .ssn_import import normalise_phone


def _normalise_text(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = value.encode("ascii", "ignore").decode("ascii")
    return " ".join(value.casefold().split())


def _digits(value):
    return normalise_phone(value)


def _ratio(left, right):
    if not left or not right:
        return 0.0
    return SequenceMatcher(None, left, right).ratio()


def _school_name(candidate):
    school = getattr(getattr(candidate, "exam_school", None), "school", None)
    return getattr(school, "name", None) or "Dugsi aan la aqoonsan"


def _school_id(candidate):
    return getattr(candidate, "school_id", None) or getattr(candidate, "exam_school_id", None)


def _candidate_values(candidate):
    full_name = _normalise_text(getattr(candidate, "full_name_snapshot", None))
    mother_name = _normalise_text(getattr(candidate, "mother_name_snapshot", None))
    phone = _digits(getattr(candidate, "phone_snapshot", None))
    gender = _normalise_text(getattr(candidate, "gender_snapshot", None))
    level = _normalise_text(getattr(candidate, "level_label", None))
    class_label = _normalise_text(getattr(candidate, "class_label", None))
    return {
        "full_name": full_name,
        "mother_name": mother_name,
        "phone": phone,
        "gender": gender,
        "level": level,
        "class_label": class_label,
        "school_id": _school_id(candidate),
    }


def _pair_finding(left, right):
    a = _candidate_values(left)
    b = _candidate_values(right)
    same_school = a["school_id"] == b["school_id"]
    name_score = _ratio(a["full_name"], b["full_name"])
    mother_score = _ratio(a["mother_name"], b["mother_name"])
    same_phone = bool(a["phone"] and a["phone"] == b["phone"])
    same_gender = bool(a["gender"] and a["gender"] == b["gender"])

    if same_school and (
        a["full_name"],
        a["mother_name"],
        a["phone"],
        a["gender"],
        a["level"],
        a["class_label"],
    ) == (
        b["full_name"],
        b["mother_name"],
        b["phone"],
        b["gender"],
        b["level"],
        b["class_label"],
    ):
        return {
            "kind": "exact",
            "score": 100,
            "reason": "Magaca, magaca hooyada, telefoonka, jinsiga iyo fasalka dhammaantood waa isku mid.",
        }

    if same_school and a["full_name"] == b["full_name"] and a["mother_name"] == b["mother_name"] and same_gender:
        return {
            "kind": "exact",
            "score": 96,
            "reason": "Magaca ardayga, hooyada iyo jinsiga waa isku mid; xog kale ayaa kala duwan ama madhan.",
        }

    if same_school and same_phone and name_score >= 0.82 and (mother_score >= 0.72 or not a["mother_name"] or not b["mother_name"]):
        return {
            "kind": "suspicious",
            "score": 91,
            "reason": "Telefoon isku mid ah iyo magac aad isugu dhow ayaa la helay.",
        }

    if same_school and same_gender and name_score >= 0.93 and mother_score >= 0.86:
        return {
            "kind": "suspicious",
            "score": 89,
            "reason": "Magaca ardayga iyo magaca hooyada aad bay isugu dhow yihiin.",
        }

    if not same_school and same_gender and name_score >= 0.96 and mother_score >= 0.92:
        return {
            "kind": "suspicious",
            "score": 78,
            "reason": "Magaca ardayga iyo hooyada waxay isku dhow yihiin, balse dugsiyadu way kala duwan yihiin; si toos ah ha loo tirtirin.",
        }

    return None


def _candidate_blocks(candidate):
    values = _candidate_values(candidate)
    school_id = values["school_id"]
    keys = set()
    if values["full_name"]:
        keys.add(("school-name", school_id, values["full_name"][:2]))
    if values["mother_name"]:
        keys.add(("school-mother", school_id, values["mother_name"][:4]))
    if values["phone"]:
        keys.add(("phone", values["phone"]))
    if values["full_name"] and values["mother_name"]:
        keys.add(("identity", values["full_name"][:3], values["mother_name"][:3]))
    return keys


def find_candidate_duplicate_groups(candidates):
    """Return exact and suspicious candidate groups without changing the DB.

    Blocking keeps this usable for large exam rosters. The detector is
    intentionally conservative: only exact same-school matches are marked as
    safe duplicate candidates; cross-school matches remain review suggestions.
    """
    candidates = list(candidates or [])
    blocks = defaultdict(list)
    for candidate in candidates:
        for key in _candidate_blocks(candidate):
            blocks[key].append(candidate)

    pair_findings = {}
    for block_candidates in blocks.values():
        for left, right in combinations(block_candidates, 2):
            pair_key = tuple(sorted((left.id, right.id)))
            if pair_key in pair_findings:
                continue
            finding = _pair_finding(left, right)
            if finding:
                pair_findings[pair_key] = (left, right, finding)

    parent = {candidate.id: candidate.id for candidate in candidates}

    def find(candidate_id):
        while parent[candidate_id] != candidate_id:
            parent[candidate_id] = parent[parent[candidate_id]]
            candidate_id = parent[candidate_id]
        return candidate_id

    def union(left_id, right_id):
        left_root = find(left_id)
        right_root = find(right_id)
        if left_root != right_root:
            parent[right_root] = left_root

    for left, right, _finding in pair_findings.values():
        union(left.id, right.id)

    grouped = defaultdict(list)
    by_id = {candidate.id: candidate for candidate in candidates}
    for candidate in candidates:
        grouped[find(candidate.id)].append(candidate)

    result = []
    for members in grouped.values():
        if len(members) < 2:
            continue
        member_ids = {member.id for member in members}
        findings = [
            finding
            for left, right, finding in pair_findings.values()
            if left.id in member_ids and right.id in member_ids
        ]
        findings.sort(key=lambda item: item["score"], reverse=True)
        best = findings[0]
        result.append({
            "kind": best["kind"],
            "score": best["score"],
            "reason": best["reason"],
            "members": sorted(members, key=lambda item: (item.full_name_snapshot.casefold(), item.id)),
            "schools": sorted({_school_name(member) for member in members}),
            "pair_count": len(findings),
        })

    result.sort(key=lambda group: (-group["score"], group["members"][0].full_name_snapshot.casefold()))
    return result
