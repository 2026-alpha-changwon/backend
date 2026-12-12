import unittest
from datetime import date, datetime, timezone

from service.benefit_screening import evaluate_candidate


AGE_RULE = {"field": "age", "operator": "GTE", "value": 65, "source_clause": "연령 요건"}
RULES = {"schema_version": 1, "all": [AGE_RULE], "any": []}
PENSION_RULES = {
    **RULES,
    "schema_version": 2,
    "application_timing": {"mode": "MONTH_BEFORE_AGE_MONTH", "age": 65},
    "income_threshold": {"year": 2026, "single_krw": 2470000, "couple_krw": 3952000},
}


def pension_evidence(spouse, income, **metadata):
    fact = {
        "status": "KNOWN", "source_type": "AGENCY", "source_label": "테스트 기관",
        "checked_at": "2026-12-01T09:00:00+09:00", "year": 2026, **metadata,
    }
    return {
        "spouse_status": {**fact, "value": spouse},
        "recognized_income_krw": {**fact, "value": income},
    }


class BenefitScreeningTests(unittest.TestCase):
    def test_pension_pre_application_wraps_year_and_does_not_borrow_previous_standard(self):
        born = date(1962, 1, 15)
        before = evaluate_candidate(PENSION_RULES, [], born, date(2026, 11, 30))
        opened = evaluate_candidate(PENSION_RULES, [], born, date(2026, 12, 1))
        afterwards = evaluate_candidate(PENSION_RULES, [], born, date(2027, 1, 15))
        self.assertEqual(before.application_timing.status, "UPCOMING")
        self.assertFalse(before.application_timing.reaches_age_next_month)
        self.assertEqual(opened.application_timing.status, "OPEN")
        self.assertTrue(opened.application_timing.reaches_age_next_month)
        self.assertEqual(opened.application_timing.age_threshold_month, date(2027, 1, 1))
        self.assertEqual(opened.application_timing.earliest_application_on, date(2026, 12, 1))
        self.assertEqual(opened.income_standard_year, 2027)
        self.assertEqual(opened.income_check_status, "STANDARD_UNAVAILABLE")
        self.assertEqual(opened.status, "INCOMPLETE")
        self.assertIn("2027년 기초연금 선정기준액", opened.missing_conditions)
        self.assertIn("기관 확인 배우자 유무", opened.missing_conditions)
        self.assertIn("기관 확인 월 소득인정액", opened.missing_conditions)
        self.assertFalse(afterwards.application_timing.reaches_age_next_month)

    def test_income_uses_only_confirmed_spouse_and_income_and_includes_threshold(self):
        born, evaluated_on = date(1950, 11, 5), date(2026, 12, 7)
        for spouse, income, status in (
            ("SINGLE", 2470000, "MET"), ("SINGLE", 2470001, "NOT_MET"),
            ("COUPLE", 3952000, "MET"), ("COUPLE", 3952001, "NOT_MET"),
            ("WITH_FAMILY", 1000000, "NEEDS_CONFIRMATION"), ("SINGLE", None, "NEEDS_CONFIRMATION"),
        ):
            with self.subTest(spouse=spouse, income=income):
                result = evaluate_candidate(
                    PENSION_RULES, [], born, evaluated_on, pension_evidence=pension_evidence(spouse, income),
                    observed_at=datetime(2026, 12, 7, tzinfo=timezone.utc),
                )
                self.assertEqual(result.income_check_status, status)
                if status in ("MET", "NOT_MET"):
                    self.assertEqual(result.income_evidence["recognized_income_krw"]["value"], income)
        for stale in ({"year": 2025}, {"checked_at": "2026-12-08T00:00:00+09:00"}, {"source_type": "SELF"}):
            with self.subTest(stale=stale):
                result = evaluate_candidate(
                    PENSION_RULES, [], born, evaluated_on, pension_evidence=pension_evidence("SINGLE", 0, **stale),
                    observed_at=datetime(2026, 12, 7, tzinfo=timezone.utc),
                )
                self.assertEqual(result.income_check_status, "NEEDS_CONFIRMATION")
                self.assertEqual(result.income_evidence, {})

    def test_no_birth_date_leaves_pension_standard_year_unconfirmed(self):
        result = evaluate_candidate(
            PENSION_RULES, [], None, date(2026, 12, 7),
            pension_evidence=pension_evidence("SINGLE", 2470000),
            observed_at=datetime(2026, 12, 7, tzinfo=timezone.utc),
        )
        self.assertIsNone(result.application_timing)
        self.assertIsNone(result.income_standard_year)
        self.assertEqual((result.status, result.income_check_status), ("INCOMPLETE", "STANDARD_UNAVAILABLE"))
        self.assertIn("기초연금 선정기준 적용 연도", result.missing_conditions)
        self.assertEqual(result.income_evidence, {})

    def test_verified_pension_only_resolves_the_configured_care_condition(self):
        condition = "수급 유형 확인"
        rules = {
            **RULES, "schema_version": 2,
            "receipt_evidence": {"source_system": "MOHW", "benefit_external_id": "BASIC_PENSION", "condition": condition},
        }
        missing = [condition, "별도 돌봄 선정"]
        born, evaluated_on = date(1950, 11, 5), date(2026, 12, 7)
        wrong = evaluate_candidate(
            rules, missing, born, evaluated_on, confirmed_receipt_types=frozenset({("DEMO", "BASIC_PENSION")}),
        )
        matched = evaluate_candidate(
            rules, missing, born, evaluated_on, confirmed_receipt_types=frozenset({("MOHW", "BASIC_PENSION")}),
        )
        self.assertEqual(wrong.missing_conditions, missing)
        self.assertEqual(matched.status, "INCOMPLETE")
        self.assertEqual(matched.missing_conditions, ["별도 돌봄 선정"])
        self.assertIn("기관이 확인한 기초연금 수급 기록", matched.reason)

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
