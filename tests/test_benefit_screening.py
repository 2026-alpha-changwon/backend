import unittest
from datetime import date

from service.benefit_screening import evaluate_candidate


AGE_RULE = {"field": "age", "operator": "GTE", "value": 65, "source_clause": "연령 요건"}
RULES = {"schema_version": 1, "all": [AGE_RULE], "any": []}


class BenefitScreeningTests(unittest.TestCase):
    def test_birthday_crosses_published_age_requirement(self):
        born = date(1961, 12, 7)
        before = evaluate_candidate(RULES, [], born, date(2026, 12, 6))
        birthday = evaluate_candidate(RULES, [], born, date(2026, 12, 7))
        self.assertEqual((before.status, before.age), ("NOT_CANDIDATE", 64))
        self.assertEqual((birthday.status, birthday.age), ("CANDIDATE", 65))

    def test_missing_information_keeps_matching_age_incomplete(self):
        evaluated_on = date(2026, 12, 7)
        result = evaluate_candidate(RULES, ["수급 유형"], date(1960, 1, 1), evaluated_on)
        self.assertEqual(result.status, "INCOMPLETE")
        self.assertEqual(result.missing_conditions, ["수급 유형"])
        self.assertIn("만 나이는 66세", result.reason)
        self.assertIn("충족했습니다", result.reason)

        unknown = evaluate_candidate(RULES, [], None, evaluated_on)
        self.assertEqual(unknown.status, "INCOMPLETE")
        self.assertEqual(unknown.missing_conditions, ["연령 요건"])

    def test_empty_and_unknown_rules_never_supply_a_candidate(self):
        evaluated = date(2026, 12, 7)
        birth = date(1950, 12, 7)
        for rules in (
            {"schema_version": 1, "all": [], "any": []},
            {**RULES, "all": [{**AGE_RULE, "field": "receipt_program_type"}]},
            {**RULES, "all": [{**AGE_RULE, "operator": "EVAL"}]},
            {**RULES, "all": [{**AGE_RULE, "value": True}]},
        ):
            with self.subTest(rules=rules):
                self.assertEqual(evaluate_candidate(rules, [], birth, evaluated).status, "INCOMPLETE")
